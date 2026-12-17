import makeWASocket, {
  Browsers, DisconnectReason, downloadMediaMessage, extractMessageContent, getContentType,
  isJidNewsletter, isJidStatusBroadcast, jidNormalizedUser,
} from "@whiskeysockets/baileys";
import { Boom } from "@hapi/boom";
import QRCode from "qrcode";
import pino from "pino";
import { createPostgresAuthState } from "./auth-store.js";
import { emitCallback } from "./callback.js";
import { pool } from "./db.js";
import { phoneFromJid, resolveOutboundJid, resolveSenderIdentity } from "./message-identity.js";
import { inboundDiagnostic } from "./gateway-diagnostics.js";
import { logoutWithCleanup } from "./logout-cleanup.js";
import { readBoundedMedia } from "./inbound-media.js";
import { deliverInvoiceDocument } from "./invoice-document.js";

const sessions = new Map();
const logger = pino({ level: process.env.LOG_LEVEL || "info", redact: {
  paths: ["qr", "message", "payload", "key", "node", "histNotification", "trace", "err.data", "error.data"], remove: true,
} });

const eventKey = (connectionId, type, suffix = crypto.randomUUID()) => `qr:${connectionId}:${type}:${suffix}`;
const messageContent = message => extractMessageContent(message) || message || {};
const textFromMessage = message => {
  const content = messageContent(message);
  return content?.conversation || content?.extendedTextMessage?.text || content?.imageMessage?.caption || content?.videoMessage?.caption || content?.documentMessage?.caption || null;
};
const mediaMetadata = message => {
  const content = messageContent(message);
  const contentType = getContentType(content);
  if (!["imageMessage", "audioMessage", "videoMessage", "documentMessage"].includes(contentType)) return null;
  const media = content[contentType];
  return {
    messageType: contentType.replace("Message", ""),
    mimeType: media?.mimetype || "application/octet-stream",
    fileName: media?.fileName || null,
  };
};
const reconnectDelay = attempt => Math.min(60_000, 2_000 * (2 ** Math.min(attempt, 5)));

async function loadIdentityMap(session) {
  try {
    const result = await pool.query(
      `select lid_jid,phone_jid from whatsapp_qr_identity_map where connection_id=$1`,
      [session.id],
    );
    for (const row of result.rows) session.lidPhoneMap.set(jidNormalizedUser(row.lid_jid), jidNormalizedUser(row.phone_jid));
  } catch (error) {
    logger.warn({ error: error.message, connectionId: session.id }, "identity_map_load_failed");
  }
}

async function persistIdentity(session, lid, phoneJid) {
  const phone = phoneFromJid(phoneJid);
  if (!lid?.endsWith("@lid") || !phone) return;
  try {
    await pool.query(
      `with old_phones as materialized (
         select distinct from_phone
         from messages
         where org_id=$2 and sender_jid=$3 and from_phone is distinct from $5
       ), saved_identity as (
         insert into whatsapp_qr_identity_map(connection_id,org_id,lid_jid,phone_jid,phone_number)
         values($1,$2,$3,$4,$5)
         on conflict(connection_id,lid_jid) do update
         set phone_jid=excluded.phone_jid,phone_number=excluded.phone_number,updated_at=now()
         returning lid_jid
       ), moved_assignment as (
         update conversation_assignments assignment
         set client_phone=$5,updated_at=now()
         where assignment.org_id=$2
           and assignment.client_phone in (select from_phone from old_phones)
           and not exists (
             select 1 from conversation_assignments existing
             where existing.org_id=$2 and existing.client_phone=$5
           )
         returning assignment.id
       )
       update messages
       set from_phone=$5
       where org_id=$2 and sender_jid=$3 and from_phone is distinct from $5`,
      [session.id, session.orgId, lid, phoneJid, phone],
    );
  } catch (error) {
    logger.warn({ error: error.message, connectionId: session.id, lid }, "identity_map_persist_failed");
  }
}

async function notify(session, eventType, payload = {}, suffix) {
  await emitCallback({ org_id: session.orgId, connection_id: session.id, event_type: eventType,
    event_key: eventKey(session.id, eventType, suffix), payload });
  if (eventType === "MESSAGE_RECEIVED") inboundDiagnostic(logger, session.id, "delivered", "api_accepted");
}

async function safeNotify(session, eventType, payload = {}, suffix) {
  for (let attempt = 0; attempt < 5; attempt += 1) {
    try { await notify(session, eventType, payload, suffix); return true; }
    catch (error) {
      logger.error({ error: error.message, connectionId: session.id, eventType, attempt: attempt + 1 }, "callback_failed");
      if (attempt < 4) await new Promise(resolve => setTimeout(resolve, 1_000 * (2 ** attempt)));
    }
  }
  return false;
}

function clearReconnect(session) {
  if (session.reconnectTimer) clearTimeout(session.reconnectTimer);
  session.reconnectTimer = null;
}

function clearConnectionWatchdog(session) {
  if (session.connectionWatchdog) clearTimeout(session.connectionWatchdog);
  session.connectionWatchdog = null;
}

function scheduleReconnect(session) {
  if (session.intentionalLogout || session.reconnectTimer) return;
  const attempt = session.reconnectAttempts || 0;
  const delay = reconnectDelay(attempt);
  session.reconnectAttempts = attempt + 1;
  session.reconnectTimer = setTimeout(() => {
    session.reconnectTimer = null;
    startSession(session.id, session.orgId).catch(error => {
      logger.error({ error: error.message, connectionId: session.id }, "reconnect_failed");
      scheduleReconnect(session);
    });
  }, delay);
  logger.info({ connectionId: session.id, delay, attempt: attempt + 1 }, "reconnect_scheduled");
}

export async function startSession(id, orgId) {
  const current = sessions.get(id);
  if (current?.intentionalLogout) return publicState(current);
  if (current?.starting || ["CONNECTED", "QR_READY", "CONNECTING"].includes(current?.status)) return publicState(current);
  const session = current || { id, orgId, status: "CONNECTING", qrDataUrl: null, qrExpiresAt: null,
    socket: null, reconnectAttempts: 0, reconnectTimer: null, connectionWatchdog: null, intentionalLogout: false,
    lidPhoneMap: new Map() };
  session.orgId = orgId;
  session.lidPhoneMap ||= new Map();
  session.starting = true;
  session.status = "CONNECTING";
  session.intentionalLogout = false;
  sessions.set(id, session);
  await loadIdentityMap(session);
  let auth;
  let socket;
  try {
    auth = await createPostgresAuthState(id);
    socket = makeWASocket({ auth: auth.state, printQRInTerminal: false, markOnlineOnConnect: false,
      syncFullHistory: false, generateHighQualityLinkPreview: false, logger: logger.child({ connectionId: id }),
      browser: Browsers.ubuntu("Chrome") });
  } catch (error) {
    session.starting = false;
    session.status = "DISCONNECTED";
    scheduleReconnect(session);
    throw error;
  }
  session.socket = socket;
  session.auth = auth;
  clearConnectionWatchdog(session);
  session.connectionWatchdog = setTimeout(() => {
    if (session.status !== "CONNECTING" || session.socket !== socket || session.intentionalLogout) return;
    logger.warn({ connectionId: id }, "connection_timeout");
    socket.end(new Error("connection_timeout"));
  }, 45_000);
  socket.ev.on("creds.update", () => {
    void auth.saveCreds().catch(() => {
      logger.error({ connectionId: id, reason: "credentials_persistence_failed" }, "qr_auth_write_failed");
      // Reconnect from persisted state, without an unhandled rejection killing
      // the entire gateway and every agency connected to it.
      try { socket.end(new Error("credentials_persistence_failed")); } catch { /* Already closed. */ }
    });
  });
  const rememberContact = contact => {
    const lid = jidNormalizedUser(String(contact?.lid || (String(contact?.id || "").endsWith("@lid") ? contact.id : "")));
    const jid = jidNormalizedUser(String(contact?.jid || (String(contact?.id || "").endsWith("@s.whatsapp.net") ? contact.id : "")));
    if (lid && phoneFromJid(jid)) {
      session.lidPhoneMap.set(lid, jid);
      void persistIdentity(session, lid, jid);
    }
  };
  socket.ev.on("contacts.upsert", contacts => contacts.forEach(rememberContact));
  socket.ev.on("contacts.update", contacts => contacts.forEach(rememberContact));
  socket.ev.on("messaging-history.set", ({ contacts }) => (contacts || []).forEach(rememberContact));
  socket.ev.on("chats.phoneNumberShare", ({ lid, jid }) => rememberContact({ lid, jid }));
  socket.ev.on("connection.update", async update => {
    try {
      if (update.qr) {
        clearConnectionWatchdog(session);
        session.status = "QR_READY";
        session.qrDataUrl = await QRCode.toDataURL(update.qr, { margin: 1, width: 320 });
        session.qrExpiresAt = new Date(Date.now() + 55_000).toISOString();
        logger.info({ connectionId: id }, "qr_ready_generated");
        await notify(session, "QR_READY", {}, String(Date.now()));
      }
      if (update.connection === "open") {
        clearConnectionWatchdog(session);
        clearReconnect(session);
        session.reconnectAttempts = 0;
        session.status = "CONNECTED"; session.qrDataUrl = null; session.qrExpiresAt = null;
        const jid = jidNormalizedUser(socket.user?.id || "");
        await safeNotify(session, "CONNECTED", { linked_jid: jid, phone_number: phoneFromJid(jid), verified_name: socket.user?.name || "WhatsApp lié" }, `${jid}:${Date.now()}`);
      }
      if (update.connection === "close") {
        clearConnectionWatchdog(session);
        const disconnectError = update.lastDisconnect?.error;
        const code = new Boom(disconnectError).output.statusCode;
        const loggedOut = code === DisconnectReason.loggedOut;
        logger.warn({
          connectionId: id,
          code,
          loggedOut,
          restartRequired: code === DisconnectReason.restartRequired,
          error: disconnectError?.message || null,
        }, "connection_closed_diagnostic");
        session.status = loggedOut ? "LOGGED_OUT" : "DISCONNECTED";
        // Reconnection must not depend on the API callback being available.
        if (loggedOut || session.intentionalLogout) {
          clearReconnect(session);
          await safeNotify(session, "LOGGED_OUT", { reason_code: code }, String(Date.now()));
          await auth.clear();
          sessions.delete(id);
        } else {
          scheduleReconnect(session);
          await safeNotify(session, "DISCONNECTED", { reason_code: code, reconnecting: true }, String(Date.now()));
        }
      }
    } catch (error) { logger.error({ error: error.message, connectionId: id }, "connection_update_failed"); }
  });
  socket.ev.on("messages.upsert", async ({ messages, type }) => {
    if (session.intentionalLogout) return;
    inboundDiagnostic(logger, id, "received", type === "notify" ? "live_batch" : "non_live_batch", messages.length);
    if (type !== "notify") {
      inboundDiagnostic(logger, id, "ignored", "non_live_batch", messages.length);
      return;
    }
    for (const item of messages) {
      try {
        const remoteJid = item.key.remoteJid || "";
        const ignored = !item.message ? "empty_message" : item.key.fromMe ? "outgoing_message" :
          isJidStatusBroadcast(remoteJid) ? "status_broadcast" : isJidNewsletter(remoteJid) ? "newsletter" : null;
        if (ignored) { inboundDiagnostic(logger, id, "ignored", ignored); continue; }
        const preferences = await pool.query(
          `select coalesce(number.auto_mark_read,false) auto_mark_read,
                  coalesce(number.group_replies_enabled,false) group_replies_enabled
           from whatsapp_qr_connections connection
           left join organization_whatsapp_numbers number on number.id=connection.whatsapp_number_id
           where connection.id=$1`, [session.id],
        );
        const preference = preferences.rows[0] || {};
        const isGroup = item.key.remoteJid?.endsWith("@g.us");
        if (isGroup && !preference.group_replies_enabled) {
          const managedGroup = await pool.query(
            `select 1 from dossiers where org_id=$1 and whatsapp_group_jid=$2 and archived_at is null limit 1`,
            [session.orgId, item.key.remoteJid],
          );
          if (!managedGroup.rowCount) { inboundDiagnostic(logger, id, "ignored", "unmanaged_group"); continue; }
        }
        let identity = resolveSenderIdentity(item.key, isGroup, session.lidPhoneMap);
        if (!isGroup && identity.senderJid?.endsWith("@lid") && identity.phone) {
          const phoneJid = `${identity.phone.replace(/\D/g, "")}@s.whatsapp.net`;
          session.lidPhoneMap.set(identity.senderJid, phoneJid);
          void persistIdentity(session, identity.senderJid, phoneJid);
        }
        const text = textFromMessage(item.message);
        const media = mediaMetadata(item.message);
        const messageType = media?.messageType || getContentType(messageContent(item.message))?.replace("Message", "") || "unknown";
        let groupName = null;
        if (isGroup) {
          try {
            const metadata = await socket.groupMetadata(item.key.remoteJid);
            groupName = metadata?.subject || null;
            (metadata?.participants || []).forEach(rememberContact);
            identity = resolveSenderIdentity(item.key, isGroup, session.lidPhoneMap);
          }
          catch (error) { logger.warn({ error: error.message, groupJid: item.key.remoteJid }, "group_metadata_unavailable"); }
        }
        let mediaBase64 = null;
        if (media) {
          try {
            const stream = await downloadMediaMessage(item, "stream", {}, { logger, reuploadRequest: socket.updateMediaMessage });
            const buffer = await readBoundedMedia(stream);
            mediaBase64 = buffer.toString("base64");
          } catch (error) {
            logger.warn({ error: error.message, connectionId: id, messageId: item.key.id }, "inbound_media_download_failed");
          }
        }
        inboundDiagnostic(logger, id, "forwarding", "api_callback");
        await notify(session, "MESSAGE_RECEIVED", { provider_message_id: item.key.id, from_phone: identity.phone,
          sender_jid: identity.senderJid,
          to_phone: phoneFromJid(socket.user?.id), text_body: text, message_type: messageType,
          group_jid: isGroup ? item.key.remoteJid : null,
          group_name: groupName,
          sender_name: item.pushName || null,
          is_newsletter: false,
          media_base64: mediaBase64,
          media_mime_type: media?.mimeType || null,
          media_file_name: media?.fileName || null,
          received_at: new Date(Number(item.messageTimestamp || Date.now() / 1000) * 1000).toISOString() }, item.key.id);
        if (preference.auto_mark_read) {
          // Read receipts must never delay or prevent inbox delivery.
          void socket.readMessages([item.key]).catch(() => inboundDiagnostic(logger, id, "warning", "mark_read_failed"));
        }
      } catch (error) {
        logger.error({ connectionId: id, stage: "failed",
          reason: error.stage === "api_callback" ? "api_callback_failed" : "message_processing_failed",
          httpStatus: Number.isInteger(error.statusCode) ? error.statusCode : undefined }, "message_callback_failed");
      }
    }
  });
  session.starting = false;
  return publicState(session);
}

export async function rehydrateSessions() {
  const result = await pool.query(
    `select id::text,org_id from whatsapp_qr_connections
     where status in ('CONNECTING','CONNECTED','DISCONNECTED') order by updated_at desc`,
  );
  for (const row of result.rows) {
    startSession(row.id, row.org_id).catch(error => logger.error({ error: error.message, connectionId: row.id }, "rehydration_failed"));
  }
  return result.rowCount;
}

export function publicState(session) {
  if (!session) return null;
  return { connection_id: session.id, status: session.status, qr_data_url: session.qrDataUrl, qr_expires_at: session.qrExpiresAt, gateway_reachable: true };
}

export function getSession(id) { return publicState(sessions.get(id)); }

export async function sendDocument(id, body) {
  return deliverInvoiceDocument(sessions.get(id), body, pool);
}

export async function sendMessage(id, to, message) {
  const session = sessions.get(id);
  if (!session?.socket || session.status !== "CONNECTED") throw new Error("whatsapp_qr_session_not_connected");
  const jid = resolveOutboundJid(to, session.lidPhoneMap);
  if (!jid) throw new Error("whatsapp_recipient_required");
  const result = await session.socket.sendMessage(jid, { text: message });
  return { success: true, provider_message_id: result?.key?.id || null };
}

export async function createGroup(id, subject, participants) {
  const session = sessions.get(id);
  if (!session?.socket || session.status !== "CONNECTED") throw new Error("whatsapp_qr_session_not_connected");
  const jids = [...new Set((participants || []).map(phone => `${String(phone).replace(/\D/g, "")}@s.whatsapp.net`))];
  if (!String(subject || "").trim() || !jids.length) throw new Error("whatsapp_group_subject_and_participants_required");
  const result = await session.socket.groupCreate(String(subject).trim().slice(0, 100), jids);
  return { success: true, group_jid: result?.id || null, subject: result?.subject || subject };
}

export async function addGroupParticipants(id, groupJid, participants) {
  const session = sessions.get(id);
  if (!session?.socket || session.status !== "CONNECTED") throw new Error("whatsapp_qr_session_not_connected");
  const jids = [...new Set((participants || []).map(phone => `${String(phone).replace(/\D/g, "")}@s.whatsapp.net`))];
  if (!String(groupJid || "").endsWith("@g.us") || !jids.length) throw new Error("whatsapp_group_and_participants_required");
  const result = await session.socket.groupParticipantsUpdate(groupJid, jids, "add");
  return { success: true, results: result };
}

export async function logoutSession(id) {
  const session = sessions.get(id);
  if (session) { session.intentionalLogout = true; clearReconnect(session); clearConnectionWatchdog(session); }
  return logoutWithCleanup(session, {
    clearAuth: () => session?.auth ? session.auth.clear() : pool.query(
      "delete from whatsapp_qr_auth_state where connection_id=$1", [id]),
    removeSession: () => sessions.delete(id),
  });
}
