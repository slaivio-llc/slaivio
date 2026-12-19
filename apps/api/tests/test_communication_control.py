"""Communication safety contracts; no live provider, database or outbound send."""
import json
from unittest.mock import Mock

import pytest

from app.ai.services import pilot_inbox_ai_service as service
from app.ai.providers import mistral_provider
from app.core.config import settings
from app.api import inbox as inbox_api
from app.ai.repositories.parcel_customer_journey_repository import _missing


def test_mistral_large_uses_low_reasoning_effort_for_customer_reply(monkeypatch):
    monkeypatch.setattr(settings, 'mistral_api_key', 'test-only')

    class Response:
        ok = True

        @staticmethod
        def json():
            return {'choices': [{'message': {'content': [
                {'type': 'thinking', 'thinking': 'private reasoning'},
                {'type': 'text', 'text': 'Bonjour, comment puis-je vous aider ?'},
            ]}, 'finish_reason': 'stop'}]}

    request = Mock(return_value=Response())
    monkeypatch.setattr(mistral_provider.requests, 'post', request)

    result = mistral_provider.MistralProvider().generate(
        messages=[{'role': 'user', 'content': 'Bonjour'}],
        model_name='mistral-large-latest', temperature=0.2, max_tokens=1400,
    )

    payload = request.call_args.kwargs['json']
    assert payload['reasoning_effort'] == 'low'
    assert result['content'][1]['text'] == 'Bonjour, comment puis-je vous aider ?'


def test_manual_draft_respects_conversation_pause_override(monkeypatch):
    monkeypatch.setattr(service, 'get_pilot_ai_settings', lambda _: {'pilot_response_mode': 'SUGGESTION_ONLY'})
    monkeypatch.setattr(service, 'effective_ai_mode', lambda *_: 'PAUSED')
    monkeypatch.setattr(service, 'conversation_ai_context', lambda *_: pytest.fail('Paused conversation must stop before context generation'))

    result = service.prepare_pilot_suggestion(org_id='agency', client_phone='+123')

    assert result == {'status': 'skipped', 'reason': 'ai_paused', 'mode': 'PAUSED'}


def test_conversation_summary_respects_conversation_pause_override(monkeypatch):
    monkeypatch.setattr(service, 'get_pilot_ai_settings', lambda _: {'pilot_response_mode': 'CONTROLLED_AUTO'})
    monkeypatch.setattr(service, 'effective_ai_mode', lambda *_: 'PAUSED')
    monkeypatch.setattr(service, 'conversation_ai_context', lambda *_: pytest.fail('Paused conversation must not be read for summary'))
    monkeypatch.setattr(service, '_provider_response', lambda *args, **kwargs: pytest.fail('Paused conversation must not call AI'))

    result = service.summarize_pilot_conversation('agency', '+123')

    assert result == {'status': 'skipped', 'reason': 'ai_paused'}


@pytest.mark.parametrize('action', ['draft', 'summary'])
def test_manual_ai_actions_respect_agency_wide_disable(monkeypatch, action):
    monkeypatch.setattr(service, 'get_pilot_ai_settings', lambda _: {'enabled': False, 'pilot_response_mode': 'CONTROLLED_AUTO'})
    monkeypatch.setattr(service, 'effective_ai_mode', lambda *_: 'CONTROLLED_AUTO')
    monkeypatch.setattr(service, 'conversation_ai_context', lambda *_: pytest.fail('Disabled AI must not read the conversation'))
    monkeypatch.setattr(service, '_provider_response', lambda *args, **kwargs: pytest.fail('Disabled AI must not call provider'))

    if action == 'draft':
        result = service.prepare_pilot_suggestion(org_id='agency', client_phone='+123')
        assert result == {'status': 'skipped', 'reason': 'ai_paused', 'mode': 'CONTROLLED_AUTO'}
    else:
        result = service.summarize_pilot_conversation('agency', '+123')
        assert result == {'status': 'skipped', 'reason': 'ai_paused'}


def test_router_normalizes_list_provider_content(monkeypatch):
    monkeypatch.setattr(service, '_provider_response', lambda *args, **kwargs: {
        'success': True,
        'content': ['KNOWLEDGE_QUERY', '|tarif Chine Kinshasa'],
    })
    result = service._route_customer_message({}, 'Et combien ?', organization_name='Agence', style='WARM')
    assert result == {'kind': 'KNOWLEDGE', 'query': 'tarif Chine Kinshasa'}


def test_router_lets_ai_judge_latest_greeting_over_older_business_context(monkeypatch):
    captured = {}

    def generate(_settings, system_prompt, user_message, **_kwargs):
        captured.update(system_prompt=system_prompt, user_message=user_message)
        return {'success': True, 'content': 'SOCIAL_RESPONSE|Salut ! Ravi de vous lire. Comment puis-je vous aider ?'}

    monkeypatch.setattr(service, '_provider_response', generate)
    result = service._route_customer_message(
        {}, 'Salut l’agence', organization_name='Agence Test', style='WARM',
        recent_messages=[{'direction': 'inbound', 'text_body': 'Combien coûte le transport ?'}],
    )

    assert result == {'kind': 'SOCIAL', 'response': 'Salut ! Ravi de vous lire. Comment puis-je vous aider ?'}
    assert 'Priorise le dernier message' in captured['system_prompt']
    assert 'Combien coûte le transport ?' in captured['user_message']
    assert 'Salut l’agence' in captured['user_message']


def test_contextual_router_receives_previous_route(monkeypatch):
    captured = {}

    def generate(settings, system, message, **kwargs):
        captured['message'] = message
        return {'success': True, 'content': 'KNOWLEDGE_QUERY|tarif Chine Kinshasa'}

    monkeypatch.setattr(service, '_provider_response', generate)
    result = service._route_customer_message({}, 'Et combien ?', organization_name='Agence',
        style='WARM', recent_messages=[{'direction': 'inbound', 'text_body': 'Chine Kinshasa ?'}])
    assert 'Chine Kinshasa' in captured['message']
    assert result['query'] == 'tarif Chine Kinshasa'


@pytest.mark.parametrize('message', ['My parcel arrived broken', 'Je veux parler à votre équipe'])
def test_semantic_handoff_in_preview_has_no_mutations(monkeypatch, message):
    monkeypatch.setattr(service, 'get_pilot_ai_settings', lambda _: {})
    monkeypatch.setattr(service, '_provider_response', lambda *args, **kwargs: {
        'success': True, 'content': 'HUMAN_REVIEW|'})
    monkeypatch.setattr(service, 'search_knowledge', lambda *args, **kwargs: pytest.fail('No retrieval needed'))
    monkeypatch.setattr(service, '_parcel_qualification', lambda *args: pytest.fail('Preview cannot mutate CRM'))
    result = service.preview_pilot_response(org_id='agency', message=message)
    assert result['decision'] == 'REVIEW_REQUIRED'
    assert result['reason'] == 'prise_en_charge_humaine'


def test_semantic_handoff_blocks_auto_reply_and_conversion(monkeypatch):
    monkeypatch.setattr(service, 'get_pilot_ai_settings', lambda _: {})
    monkeypatch.setattr(service, 'conversation_ai_context', lambda *args: {
        'org_id': 'agency', 'source_message': 'My parcel arrived broken',
        'source_message_id': 'message', 'organization_name': 'Agence'})
    monkeypatch.setattr(service, '_provider_response', lambda *args, **kwargs: {
        'success': True, 'content': 'HUMAN_REVIEW|'})
    monkeypatch.setattr(service, 'log_ai_run', lambda **kwargs: {})
    monkeypatch.setattr(service, '_parcel_qualification', lambda *args: pytest.fail('Must not convert'))
    result = service.prepare_pilot_suggestion(org_id='agency', client_phone='+123', response_mode='CONTROLLED_AUTO')
    assert not result['eligible_for_auto']
    assert result['intent'] == 'HUMAN_REVIEW'
    assert result['reason'] == 'prise_en_charge_humaine'


@pytest.mark.parametrize('message', ['Je veux un remboursement', 'Modifier mon dossier'])
def test_sensitive_requests_never_qualify_or_convert(monkeypatch, message):
    monkeypatch.setattr(service, 'get_pilot_ai_settings', lambda _: {})
    monkeypatch.setattr(service, 'conversation_ai_context', lambda *args: {
        'org_id': 'agency', 'source_message': message, 'source_message_id': 'message',
        'organization_name': 'Agence'})
    monkeypatch.setattr(service, 'log_ai_run', lambda **kwargs: {})
    monkeypatch.setattr(service, '_parcel_qualification', lambda *args: pytest.fail('Must not mutate CRM'))
    result = service.prepare_pilot_suggestion(org_id='agency', client_phone='+123', response_mode='CONTROLLED_AUTO')
    assert not result['eligible_for_auto']
    assert result['risk_level'] != 'SAFE'


def test_manual_suggestion_does_not_create_client(monkeypatch):
    monkeypatch.setattr(service, 'get_pilot_ai_settings', lambda _: {})
    monkeypatch.setattr(service, 'conversation_ai_context', lambda *args: {
        'org_id': 'agency', 'source_message': 'Bonjour', 'source_message_id': 'message',
        'organization_name': 'Agence'})
    monkeypatch.setattr(service, '_route_customer_message', lambda *args, **kwargs: {'kind': 'SOCIAL', 'response': 'Bonjour !'})
    monkeypatch.setattr(service, '_parcel_qualification', lambda *args: pytest.fail('Must not mutate CRM'))
    monkeypatch.setattr(service, 'create_ai_draft', lambda **kwargs: {'id': 'draft'})
    monkeypatch.setattr(service, 'log_ai_run', lambda **kwargs: {})
    assert service.prepare_pilot_suggestion(org_id='agency', client_phone='+123', response_mode='SUGGESTION_ONLY')['status'] == 'ok'


@pytest.mark.parametrize('confirmed,confidence', [(False, 1), (True, 0.5), (True, True), (True, 2)])
def test_registration_requires_confirmed_intent_and_valid_confidence(monkeypatch, confirmed, confidence):
    monkeypatch.setattr(service, 'is_parcel_organization', lambda _: True)
    monkeypatch.setattr(service, '_provider_response', lambda *args, **kwargs: {
        'success': True, 'content': json.dumps({'stage': 'QUALIFIED', 'customer_type': 'individual',
            'full_name': 'Jean Mukendi', 'service_intent_confirmed': confirmed, 'confidence': confidence})})
    monkeypatch.setattr(service, 'upsert_journey', lambda org, phone, values, **kwargs: values)
    monkeypatch.setattr(service, 'convert_journey', lambda *args: pytest.fail('No confirmed registration'), raising=False)
    result = service._parcel_qualification({}, {'org_id': 'agency'}, '+123')
    assert result is not None
    assert result['journey']['stage'] == 'INTERESTED'


def test_individual_location_is_not_mandatory():
    assert _missing({'full_name': 'Jean Mukendi', 'customer_type': 'individual'}) == []


def test_qualified_whatsapp_prospect_waits_for_agency_by_default(monkeypatch):
    monkeypatch.setattr(service, 'is_parcel_organization', lambda _: True)
    extracted = {'stage': 'QUALIFIED', 'customer_type': 'individual', 'full_name': 'Jean Mukendi',
                 'service_intent_confirmed': True, 'confidence': 0.95}
    monkeypatch.setattr(service, '_provider_response', lambda *args, **kwargs: {
        'success': True, 'content': json.dumps(extracted)})
    monkeypatch.setattr(service, 'upsert_journey', lambda org, phone, values, **kwargs: {
        **values, 'missing_fields': _missing(values)})
    monkeypatch.setattr(service, 'convert_journey', lambda *args: pytest.fail('Prospect conversion needs an explicit agency action'), raising=False)
    result = service._parcel_qualification({}, {'org_id': 'agency'}, '+123')
    assert result is not None
    assert result['client'] is None
    assert result is not None
    assert result['journey']['stage'] == 'QUALIFIED'
    assert result is not None
    assert 'doit confirmer votre inscription' in result['reply']


def test_qualified_whatsapp_prospect_can_be_created_when_agency_opted_in(monkeypatch):
    monkeypatch.setattr(service, 'is_parcel_organization', lambda _: True)
    extracted = {'stage': 'QUALIFIED', 'customer_type': 'individual', 'full_name': 'Jean Mukendi',
                 'service_intent_confirmed': True, 'confidence': 0.95}
    monkeypatch.setattr(service, '_provider_response', lambda *args, **kwargs: {
        'success': True, 'content': json.dumps(extracted)})
    monkeypatch.setattr(service, 'upsert_journey', lambda org, phone, values, **kwargs: {
        **values, 'missing_fields': _missing(values)})
    monkeypatch.setattr(service, 'convert_journey', lambda org, phone: {'id': 'client', 'display_name': 'Jean Mukendi'})
    result = service._parcel_qualification({'auto_create_qualified_whatsapp_clients': True}, {'org_id': 'agency'}, '+123')
    assert result is not None
    assert result['client']['id'] == 'client'
    assert result is not None
    assert 'fiche client est créée' in result['reply']


def test_agency_can_confirm_qualified_prospect_conversion(monkeypatch):
    monkeypatch.setattr(inbox_api, 'convert_journey', lambda org, phone, actor: {
        'id': 'client', 'client_reference': 'CLI-1',
    })
    result = inbox_api.convert_conversation_prospect('+243812345678', {
        'org_id': 'agency', 'user_id': 'agent',
    })
    assert result['client']['id'] == 'client'


def test_unqualified_prospect_conversion_returns_conflict(monkeypatch):
    monkeypatch.setattr(inbox_api, 'convert_journey', lambda *args: None)
    with pytest.raises(inbox_api.HTTPException) as error:
        inbox_api.convert_conversation_prospect('+243812345678', {'org_id': 'agency', 'user_id': 'agent'})
    assert error.value.status_code == 409


def test_rejected_answer_cannot_be_promoted_by_qualification(monkeypatch):
    monkeypatch.setattr(service, 'get_pilot_ai_settings', lambda _: {})
    monkeypatch.setattr(service, 'conversation_ai_context', lambda *args: {
        'org_id': 'agency', 'source_message': 'Quels délais ?', 'source_message_id': 'message',
        'organization_name': 'Agence'})
    monkeypatch.setattr(service, '_route_customer_message', lambda *args, **kwargs: {'kind': 'KNOWLEDGE', 'query': 'délais'})
    monkeypatch.setattr(service, 'search_knowledge', lambda *args, **kwargs: [
        {'id': 'knowledge', 'title': 'Délai', 'content': 'Délai : 12 jours', 'rank': 1}])
    monkeypatch.setattr(service, 'parcel_operational_knowledge', lambda _: [])
    monkeypatch.setattr(service, '_provider_response', lambda *args, **kwargs: {'success': True, 'content': 'ANSWER|Dans 5 jours.'})
    monkeypatch.setattr(service, '_parcel_qualification', lambda *args: pytest.fail('Rejected answer cannot qualify'))
    monkeypatch.setattr(service, 'log_ai_run', lambda **kwargs: {})
    result = service.prepare_pilot_suggestion(org_id='agency', client_phone='+123', response_mode='CONTROLLED_AUTO')
    assert not result['eligible_for_auto']
    assert result['reason'] == 'information_chiffree_non_sourcee'


def test_ai_abstention_with_published_knowledge_is_not_auto_sent(monkeypatch):
    provider_results = iter([
        {'success': True, 'content': 'KNOWLEDGE_QUERY|tarif Chine Kinshasa'},
        {'success': True, 'content': [{'type': 'text', 'text': 'NEEDS_REVIEW|La source ne précise pas le tarif demandé.'}]},
    ])
    prompts = []
    monkeypatch.setattr(service, 'get_pilot_ai_settings', lambda _: {
        'enabled': True, 'pilot_response_mode': 'CONTROLLED_AUTO',
        'auto_reply_min_confidence': 0.75,
    })
    monkeypatch.setattr(service, 'effective_ai_mode', lambda *_: 'CONTROLLED_AUTO')
    monkeypatch.setattr(service, 'conversation_ai_context', lambda *_: {
        'org_id': 'agency', 'source_message': 'Tarif Chine Kinshasa ?',
        'source_message_id': 'message', 'source_message_type': 'conversation',
        'organization_name': 'Agence Test', 'recent_messages': [],
    })
    def generate(_settings, system_prompt, _message, **_kwargs):
        prompts.append(system_prompt)
        return next(provider_results)

    monkeypatch.setattr(service, '_provider_response', generate)
    monkeypatch.setattr(service, 'search_knowledge', lambda *args, **kwargs: [
        {'id': 'knowledge-id', 'title': 'Tarif Chine Kinshasa',
         'content': 'Consultez notre équipe pour le tarif.', 'rank': 1.0},
    ])
    monkeypatch.setattr(service, 'parcel_operational_knowledge', lambda _: [])
    monkeypatch.setattr(service, 'log_ai_run', lambda **kwargs: {})
    monkeypatch.setattr(service, 'create_ai_draft', lambda **kwargs: pytest.fail('Uncertain auto answer must not be queued as sendable'))

    result = service.prepare_pilot_suggestion(
        org_id='agency', client_phone='+123', response_mode='CONTROLLED_AUTO',
    )

    assert result['eligible_for_auto'] is False
    assert result['risk_level'] == 'REVIEW'
    assert result['reason'] == 'reponse_non_etayee'
    assert 'ANSWER|' in prompts[-1]
    assert 'NEEDS_REVIEW|' in prompts[-1]


def test_unclassified_generated_fallback_is_never_auto_sent(monkeypatch):
    monkeypatch.setattr(service, 'get_pilot_ai_settings', lambda _: {'enabled': True, 'auto_reply_min_confidence': 0.75})
    monkeypatch.setattr(service, 'effective_ai_mode', lambda *_: 'CONTROLLED_AUTO')
    monkeypatch.setattr(service, 'conversation_ai_context', lambda *_: {
        'org_id': 'agency', 'source_message': 'Bonjour', 'source_message_id': 'message',
        'source_message_type': 'conversation', 'organization_name': 'Agence Test', 'recent_messages': [],
    })
    monkeypatch.setattr(service, '_route_customer_message', lambda *args, **kwargs: {'kind': 'KNOWLEDGE', 'query': 'bonjour'})
    monkeypatch.setattr(service, 'search_knowledge', lambda *args, **kwargs: [
        {'id': 'knowledge-id', 'title': 'Accueil', 'content': 'Bienvenue chez nous.', 'rank': 1.0},
    ])
    monkeypatch.setattr(service, 'parcel_operational_knowledge', lambda _: [])
    monkeypatch.setattr(service, '_provider_response', lambda *args, **kwargs: {
        'success': True, 'content': 'Je n’ai pas encore assez d’informations fiables pour vous répondre. Pouvez-vous préciser votre demande ?',
    })
    monkeypatch.setattr(service, 'log_ai_run', lambda **kwargs: {})
    monkeypatch.setattr(service, 'create_ai_draft', lambda **kwargs: pytest.fail('Unclassified fallback must not be sent'))

    result = service.prepare_pilot_suggestion(org_id='agency', client_phone='+123', response_mode='CONTROLLED_AUTO')

    assert result['eligible_for_auto'] is False
    assert result['risk_level'] == 'REVIEW'
    assert result['reason'] == 'reponse_ia_non_validee'


def test_no_match_rechecks_if_latest_message_is_social(monkeypatch):
    provider_results = iter([
        {'success': True, 'content': 'KNOWLEDGE_QUERY|bonjour'},
        {'success': True, 'content': 'SOCIAL_RESPONSE|Bonjour ! Bienvenue chez nous. Que puis-je faire pour vous ?'},
    ])
    monkeypatch.setattr(service, 'get_pilot_ai_settings', lambda _: {'enabled': True, 'auto_reply_min_confidence': 0.75})
    monkeypatch.setattr(service, 'effective_ai_mode', lambda *_: 'CONTROLLED_AUTO')
    monkeypatch.setattr(service, 'conversation_ai_context', lambda *_: {
        'org_id': 'agency', 'source_message': 'Bonjour', 'source_message_id': 'message',
        'source_message_type': 'conversation', 'organization_name': 'Agence Test', 'recent_messages': [
            {'direction': 'inbound', 'text_body': 'Tarif Chine Kinshasa ?'},
        ],
    })
    monkeypatch.setattr(service, '_provider_response', lambda *args, **kwargs: next(provider_results))
    monkeypatch.setattr(service, 'search_knowledge', lambda *args, **kwargs: [])
    monkeypatch.setattr(service, 'parcel_operational_knowledge', lambda _: [])
    monkeypatch.setattr(service, '_customer_safe_operational_context', lambda *_: '')
    monkeypatch.setattr(service, '_parcel_qualification', lambda *args: None)
    monkeypatch.setattr(service, 'create_ai_draft', lambda **kwargs: {'id': 'draft'})
    monkeypatch.setattr(service, 'log_ai_run', lambda **kwargs: {})

    result = service.prepare_pilot_suggestion(org_id='agency', client_phone='+123', response_mode='CONTROLLED_AUTO')

    assert result['eligible_for_auto'] is True, {k: result.get(k) for k in ('response_text', 'reason', 'risk_level', 'route_kind', 'intent')}
    assert result['intent'] == service.CONVERSATIONAL_INTENT
    assert result['response_text'] == 'Bonjour ! Bienvenue chez nous. Que puis-je faire pour vous ?'


def test_social_recheck_accepts_natural_unmarked_reply_after_ai_validation(monkeypatch):
    provider_results = iter([
        {'success': True, 'content': 'Bonjour ! Bienvenue chez nous. Que puis-je faire pour vous ?'},
        {'success': True, 'content': 'SOCIAL.'},
    ])
    monkeypatch.setattr(service, '_provider_response', lambda *args, **kwargs: next(provider_results))

    response = service._recover_social_response(
        {}, 'Bonjour', organization_name='Agence Test', style='PROFESSIONAL',
    )

    assert response == 'Bonjour ! Bienvenue chez nous. Que puis-je faire pour vous ?'


def test_social_recheck_uses_independent_semantic_classifier_after_router_abstains(monkeypatch):
    provider_results = iter([
        {'success': True, 'content': 'NEEDS_KNOWLEDGE|'},
        {'success': True, 'content': 'SOCIAL — salutation sans demande métier'},
        {'success': True, 'content': 'Bonjour ! Bienvenue chez nous. Comment puis-je vous aider ?'},
    ])
    monkeypatch.setattr(service, '_provider_response', lambda *args, **kwargs: next(provider_results))

    response = service._recover_social_response(
        {}, 'Salut', organization_name='Agence Test', style='PROFESSIONAL',
    )

    assert response == 'Bonjour ! Bienvenue chez nous. Comment puis-je vous aider ?'


def test_empty_knowledge_greeting_is_auto_reply_eligible_after_semantic_recovery(monkeypatch):
    provider_results = iter([
        {'success': True, 'content': 'NEEDS_KNOWLEDGE|'},
        {'success': True, 'content': 'SOCIAL — salutation sans demande métier'},
        {'success': True, 'content': 'Bonjour ! Bienvenue chez nous. Comment puis-je vous aider ?'},
    ])
    recovery_inputs = []
    monkeypatch.setattr(service, 'get_pilot_ai_settings', lambda _: {
        'enabled': True, 'auto_reply_min_confidence': 0.75,
    })
    monkeypatch.setattr(service, 'effective_ai_mode', lambda *_: 'CONTROLLED_AUTO')
    monkeypatch.setattr(service, 'conversation_ai_context', lambda *_: {
        'org_id': 'agency', 'source_message': 'Bonsoir l’agence MKF', 'source_message_id': 'message',
        'source_message_type': 'conversation', 'organization_name': 'Agence Test',
        'recent_messages': [{'direction': 'inbound', 'text_body': 'Tarif Chine Kinshasa ?'}],
    })
    monkeypatch.setattr(service, '_route_customer_message', lambda *args, **kwargs: {
        'kind': 'KNOWLEDGE', 'query': 'Bonsoir l’agence MKF',
    })
    def generate(_settings, _prompt, user_message, **_kwargs):
        recovery_inputs.append(user_message)
        return next(provider_results)

    monkeypatch.setattr(service, '_provider_response', generate)
    monkeypatch.setattr(service, 'search_knowledge', lambda *args, **kwargs: [])
    monkeypatch.setattr(service, 'parcel_operational_knowledge', lambda _: [])
    monkeypatch.setattr(service, '_customer_safe_operational_context', lambda *_: '')
    monkeypatch.setattr(service, '_parcel_qualification', lambda *args: None)
    monkeypatch.setattr(service, 'create_ai_draft', lambda **kwargs: {'id': 'draft'})
    monkeypatch.setattr(service, 'log_ai_run', lambda **kwargs: {})

    result = service.prepare_pilot_suggestion(
        org_id='agency', client_phone='+123', response_mode='CONTROLLED_AUTO',
    )

    assert result['eligible_for_auto'] is True
    assert result['intent'] == service.CONVERSATIONAL_INTENT
    assert result['reason'] == 'interaction_conversationnelle'
    assert result['response_text'].startswith('Bonjour !')
    assert all('Tarif Chine Kinshasa' not in item for item in recovery_inputs)


def test_social_recovery_accepts_classifier_explanation_with_clear_social_label(monkeypatch):
    provider_results = iter([
        {'success': True, 'content': 'NEEDS_KNOWLEDGE|'},
        {'success': True, 'content': 'Le message relève de la catégorie SOCIAL : c’est une salutation.'},
        {'success': True, 'content': 'Bonjour ! Comment puis-je vous aider ?'},
    ])
    monkeypatch.setattr(service, '_provider_response', lambda *args, **kwargs: next(provider_results))

    response = service._recover_social_response(
        {}, 'Salut cher Agence', organization_name='Agence Test', style='PROFESSIONAL',
    )

    assert response == 'Bonjour ! Comment puis-je vous aider ?'


def test_social_recovery_rejects_mixed_social_and_business_classifier(monkeypatch):
    provider_results = iter([
        {'success': True, 'content': 'NEEDS_KNOWLEDGE|'},
        {'success': True, 'content': 'SOCIAL, mais BUSINESS car le client demande un tarif.'},
    ])
    monkeypatch.setattr(service, '_provider_response', lambda *args, **kwargs: next(provider_results))
    diagnostics = {}

    response = service._recover_social_response(
        {}, 'Tarif Chine Kinshasa ?', organization_name='Agence Test',
        style='PROFESSIONAL', diagnostics=diagnostics,
    )

    assert response is None
    assert diagnostics['stage'] == 'CLASSIFIER_BUSINESS'


def test_social_recovery_does_not_silence_customer_on_unrecognized_classifier_format(monkeypatch):
    provider_results = iter([
        {'success': True, 'content': 'NEEDS_KNOWLEDGE|'},
        {'success': True, 'content': 'C’est une salutation courtoise.'},
        {'success': True, 'content': 'Bonjour ! Ravi de vous lire. Comment puis-je vous aider ?'},
        {'success': True, 'content': 'SOCIAL — réponse naturelle à une salutation.'},
    ])
    monkeypatch.setattr(service, '_provider_response', lambda *args, **kwargs: next(provider_results))
    diagnostics = {}

    response = service._recover_social_response(
        {}, 'Salut cher Agence', organization_name='Agence Test',
        style='PROFESSIONAL', diagnostics=diagnostics,
    )

    assert response == 'Bonjour ! Ravi de vous lire. Comment puis-je vous aider ?'
    assert diagnostics['stage'] == 'SEMANTIC_REPLY_READY'


def test_social_recovery_retries_when_provider_returns_empty_reply(monkeypatch):
    provider_results = iter([
        {'success': True, 'content': 'NEEDS_KNOWLEDGE|'},
        {'success': True, 'content': 'SOCIAL'},
        {'success': True, 'content': None},
        {'success': True, 'content': 'Bonjour ! Comment puis-je vous aider ?'},
    ])
    monkeypatch.setattr(service, '_provider_response', lambda *args, **kwargs: next(provider_results))

    response = service._recover_social_response(
        {}, 'Bonjour l’agence', organization_name='Agence Test', style='PROFESSIONAL',
    )

    assert response == 'Bonjour ! Comment puis-je vous aider ?'


def test_controlled_whatsapp_uses_one_direct_mistral_completion_for_greeting(monkeypatch):
    settings = {
        'enabled': True, 'provider': 'MISTRAL', 'model_name': 'mistral-large-latest',
        'temperature': 0.2, 'max_tokens': 700, 'auto_reply_min_confidence': 0.75,
        'pilot_use_organization_name': True,
    }
    monkeypatch.setattr(service, 'get_pilot_ai_settings', lambda _: settings)
    monkeypatch.setattr(service, 'effective_ai_mode', lambda *_: 'CONTROLLED_AUTO')
    monkeypatch.setattr(service, 'conversation_ai_context', lambda *_: {
        'org_id': 'agency', 'source_message': 'Salut cher Agence',
        'source_message_id': 'message-1', 'source_message_type': 'conversation',
        'organization_name': 'Agence Test', 'recent_messages': [],
        'customer_journey': {}, 'customer_profile': {},
    })
    monkeypatch.setattr(service, 'search_knowledge', lambda *args, **kwargs: [])
    monkeypatch.setattr(service, 'parcel_operational_knowledge', lambda _: [])
    monkeypatch.setattr(service, '_customer_safe_operational_context', lambda *_: '')
    monkeypatch.setattr(service, 'create_ai_draft', lambda **kwargs: {'id': 'draft-1'})
    monkeypatch.setattr(service, 'log_ai_run', lambda **kwargs: {})
    calls = []

    def generate(_settings, system_prompt, user_message, **kwargs):
        calls.append((system_prompt, user_message, kwargs))
        return {'success': True, 'content': 'Bonjour ! Ravi de vous lire. Comment puis-je vous aider ?'}

    monkeypatch.setattr(service, '_provider_response', generate)

    result = service.prepare_pilot_suggestion(
        org_id='agency', client_phone='+123', event_key='whatsapp:message-1',
        response_mode='CONTROLLED_AUTO',
    )

    assert result['eligible_for_auto'] is True
    assert result['route_kind'] == 'DIRECT_MISTRAL'
    assert result['response_text'].startswith('Bonjour !')
    assert len(calls) == 1
    assert 'Salut cher Agence' in calls[0][1]
    assert 'explicitement demandée' in calls[0][0]


def test_controlled_whatsapp_records_actual_mistral_failure(monkeypatch):
    settings = {
        'enabled': True, 'provider': 'MISTRAL', 'model_name': 'mistral-large-latest',
        'temperature': 0.2, 'max_tokens': 700, 'auto_reply_min_confidence': 0.75,
        'pilot_use_organization_name': True,
    }
    monkeypatch.setattr(service, 'get_pilot_ai_settings', lambda _: settings)
    monkeypatch.setattr(service, 'effective_ai_mode', lambda *_: 'CONTROLLED_AUTO')
    monkeypatch.setattr(service, 'conversation_ai_context', lambda *_: {
        'org_id': 'agency', 'source_message': 'Bonjour', 'source_message_id': 'message-2',
        'source_message_type': 'conversation', 'organization_name': 'Agence Test',
        'recent_messages': [], 'customer_journey': {}, 'customer_profile': {},
    })
    monkeypatch.setattr(service, 'search_knowledge', lambda *args, **kwargs: [])
    monkeypatch.setattr(service, 'parcel_operational_knowledge', lambda _: [])
    monkeypatch.setattr(service, '_customer_safe_operational_context', lambda *_: '')
    audit = []
    monkeypatch.setattr(service, 'log_ai_run', lambda **kwargs: audit.append(kwargs))
    monkeypatch.setattr(service, '_provider_response', lambda *args, **kwargs: {
        'success': False, 'status_code': 429, 'error': 'rate_limit',
    })

    result = service.prepare_pilot_suggestion(
        org_id='agency', client_phone='+123', event_key='whatsapp:message-2',
        response_mode='CONTROLLED_AUTO',
    )

    assert result['status'] == 'skipped'
    assert result['reason'] == 'mistral_chat_failed'
    assert audit[-1]['metadata']['provider_status'] == 429


def test_mistral_text_normalizer_reads_nested_visible_content_blocks():
    content = [
        {'type': 'text', 'text': [{'type': 'output_text', 'text': 'Bonjour'}]},
        {'type': 'citation', 'citation': {'url': 'https://example.test'}},
        {'type': 'text', 'content': ' !'},
    ]

    assert service._normalize_provider_text(content) == 'Bonjour !'


def test_provider_uses_nonzero_reply_budget_even_if_dashboard_value_is_zero(monkeypatch):
    calls = []

    class Provider:
        def generate(self, **kwargs):
            calls.append(kwargs)
            return {'success': True, 'content': 'ok'}

    monkeypatch.setattr(service, 'get_provider', lambda _: Provider())
    settings = {
        'provider': 'MISTRAL', 'model_name': 'mistral-large-latest',
        'temperature': 0.2, 'max_tokens': 0,
    }

    service._provider_response(settings, 'system', 'message', max_tokens=320)
    service._provider_response(settings, 'system', 'classifier', max_tokens=12)

    assert calls[0]['max_tokens'] == 320
    assert calls[1]['max_tokens'] == 12


def test_no_reply_complaint_is_treated_as_social_without_fixed_phrase_matching(monkeypatch):
    provider_results = iter([
        {'success': True, 'content': 'NEEDS_KNOWLEDGE|'},
        {'success': True, 'content': 'SOCIAL — plainte conversationnelle sur le silence de l’agence'},
        {'success': True, 'content': 'Désolé pour cette attente. Je suis là pour vous aider ; dites-moi ce dont vous avez besoin.'},
    ])
    monkeypatch.setattr(service, '_provider_response', lambda *args, **kwargs: next(provider_results))

    response = service._recover_social_response(
        {}, 'Pourquoi vous ne répondez pas ??', organization_name='Agence Test',
        style='PROFESSIONAL',
    )

    assert response.startswith('Désolé pour cette attente.')


def test_unmarked_natural_answer_requires_ai_support_check(monkeypatch):
    provider_results = iter([
        {'success': True, 'content': 'KNOWLEDGE_QUERY|salutation'},
        {'success': True, 'content': 'Bonjour ! Bienvenue chez nous. Comment puis-je vous aider ?'},
        {'success': True, 'content': 'SUPPORTED.'},
    ])
    monkeypatch.setattr(service, 'get_pilot_ai_settings', lambda _: {'enabled': True, 'auto_reply_min_confidence': 0.75})
    monkeypatch.setattr(service, 'effective_ai_mode', lambda *_: 'CONTROLLED_AUTO')
    monkeypatch.setattr(service, 'conversation_ai_context', lambda *_: {
        'org_id': 'agency', 'source_message': 'Salut l’agence', 'source_message_id': 'message',
        'source_message_type': 'conversation', 'organization_name': 'Agence Test', 'recent_messages': [],
    })
    monkeypatch.setattr(service, '_provider_response', lambda *args, **kwargs: next(provider_results))
    monkeypatch.setattr(service, 'search_knowledge', lambda *args, **kwargs: [
        {'id': 'knowledge-id', 'title': 'Accueil', 'content': 'Quand un client salue, lui répondre gentiment et lui demander ce qu’il veut.', 'rank': 1.0},
    ])
    monkeypatch.setattr(service, 'parcel_operational_knowledge', lambda _: [])
    monkeypatch.setattr(service, '_customer_safe_operational_context', lambda *_: '')
    monkeypatch.setattr(service, '_parcel_qualification', lambda *args: None)
    monkeypatch.setattr(service, 'create_ai_draft', lambda **kwargs: {'id': 'draft'})
    monkeypatch.setattr(service, 'log_ai_run', lambda **kwargs: {})

    result = service.prepare_pilot_suggestion(org_id='agency', client_phone='+123', response_mode='CONTROLLED_AUTO')

    assert result['eligible_for_auto'] is True
    assert result['response_text'] == 'Bonjour ! Bienvenue chez nous. Comment puis-je vous aider ?'


def test_rejected_knowledge_reply_rechecks_latest_message_as_social(monkeypatch):
    provider_results = iter([
        {'success': True, 'content': 'Je ne peux pas répondre à cette question.'},
        {'success': True, 'content': 'REVIEW'},
        {'success': True, 'content': 'SOCIAL_RESPONSE|Bonjour ! Bienvenue chez nous. Que puis-je faire pour vous ?'},
    ])
    monkeypatch.setattr(service, 'get_pilot_ai_settings', lambda _: {'enabled': True, 'auto_reply_min_confidence': 0.75})
    monkeypatch.setattr(service, 'effective_ai_mode', lambda *_: 'CONTROLLED_AUTO')
    monkeypatch.setattr(service, 'conversation_ai_context', lambda *_: {
        'org_id': 'agency', 'source_message': 'Bonjour', 'source_message_id': 'message',
        'source_message_type': 'conversation', 'organization_name': 'Agence Test', 'recent_messages': [
            {'direction': 'inbound', 'text_body': 'Tarif Chine Kinshasa ?'},
        ],
    })
    monkeypatch.setattr(service, '_route_customer_message', lambda *args, **kwargs: {
        'kind': 'KNOWLEDGE', 'query': 'salutation',
    })
    monkeypatch.setattr(service, '_provider_response', lambda *args, **kwargs: next(provider_results))
    monkeypatch.setattr(service, 'search_knowledge', lambda *args, **kwargs: [
        {'id': 'knowledge-id', 'title': 'Accueil', 'content': 'Répondre gentiment au client qui salue.', 'rank': 1.0},
    ])
    monkeypatch.setattr(service, 'parcel_operational_knowledge', lambda _: [])
    monkeypatch.setattr(service, '_customer_safe_operational_context', lambda *_: '')
    monkeypatch.setattr(service, '_parcel_qualification', lambda *args: None)
    monkeypatch.setattr(service, 'create_ai_draft', lambda **kwargs: {'id': 'draft'})
    monkeypatch.setattr(service, 'log_ai_run', lambda **kwargs: {})

    result = service.prepare_pilot_suggestion(org_id='agency', client_phone='+123', response_mode='CONTROLLED_AUTO')

    assert result['eligible_for_auto'] is True
    assert result['intent'] == service.CONVERSATIONAL_INTENT
    assert result['response_text'] == 'Bonjour ! Bienvenue chez nous. Que puis-je faire pour vous ?'


def test_marked_generic_abstention_is_rejected_and_service_remark_gets_social_reply(monkeypatch):
    provider_results = iter([
        {'success': True, 'content': 'ANSWER|Je n’ai pas encore assez d’informations fiables pour vous répondre.'},
        {'success': True, 'content': 'REVIEW'},
        {'success': True, 'content': 'SOCIAL_RESPONSE|Désolé pour cette attente. Nous sommes bien là ; dites-moi ce que vous souhaitez savoir.'},
    ])
    monkeypatch.setattr(service, 'get_pilot_ai_settings', lambda _: {
        'enabled': True, 'auto_reply_min_confidence': 0.75,
    })
    monkeypatch.setattr(service, 'effective_ai_mode', lambda *_: 'CONTROLLED_AUTO')
    monkeypatch.setattr(service, 'conversation_ai_context', lambda *_: {
        'org_id': 'agency', 'source_message': 'Salut vous ne répondez pas??',
        'source_message_id': 'message', 'source_message_type': 'conversation',
        'organization_name': 'Agence Test', 'recent_messages': [],
    })
    monkeypatch.setattr(service, '_route_customer_message', lambda *args, **kwargs: {
        'kind': 'KNOWLEDGE', 'query': 'réponse de l’agence',
    })
    monkeypatch.setattr(service, '_provider_response', lambda *args, **kwargs: next(provider_results))
    monkeypatch.setattr(service, 'search_knowledge', lambda *args, **kwargs: [
        {'id': 'knowledge-id', 'title': 'Accueil', 'content': 'Bienvenue chez nous.', 'rank': 1.0},
    ])
    monkeypatch.setattr(service, 'parcel_operational_knowledge', lambda _: [])
    monkeypatch.setattr(service, '_customer_safe_operational_context', lambda *_: '')
    monkeypatch.setattr(service, '_parcel_qualification', lambda *args: None)
    monkeypatch.setattr(service, 'create_ai_draft', lambda **kwargs: {'id': 'draft'})
    monkeypatch.setattr(service, 'log_ai_run', lambda **kwargs: {})

    result = service.prepare_pilot_suggestion(
        org_id='agency', client_phone='+123', response_mode='CONTROLLED_AUTO',
    )

    assert result['eligible_for_auto'] is True, {k: result.get(k) for k in ('response_text', 'reason', 'risk_level', 'intent')}
    assert result['intent'] == service.CONVERSATIONAL_INTENT
    assert result['reason'] == 'interaction_conversationnelle'
    assert result['response_text'].startswith('Désolé pour cette attente.')


def test_audit_keeps_operational_provenance_outside_uuid_array(monkeypatch):
    from app.ai.repositories import pilot_inbox_ai_repository as repository
    captured = {}

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, query, params):
            captured.update(params)
            return self

        def mappings(self):
            return self

        def one(self):
            return {'id': 'run'}

    class Engine:
        def begin(self):
            return Connection()

    monkeypatch.setattr(repository, 'engine', Engine())
    knowledge_id = 'f4ac8e09-4b6e-4d8e-91ba-dc13ca18af3a'
    repository.log_ai_run(org_id='agency', client_phone='+123', event_key='event',
        response_mode='CONTROLLED_AUTO', outcome='AUTO_SENT',
        source_ids=[knowledge_id, 'service:123', 'location:456'])
    assert captured['source_ids'] == [knowledge_id]
    assert json.loads(captured['metadata'])['operational_source_ids'] == ['service:123', 'location:456']


def test_human_takeover_during_generation_prevents_send(monkeypatch):
    modes = iter(['CONTROLLED_AUTO', 'PAUSED'])
    monkeypatch.setattr(service, 'effective_ai_mode', lambda *args: next(modes))
    monkeypatch.setattr(service, 'get_ai_run', lambda *args: None)
    monkeypatch.setattr(service, 'get_pilot_ai_settings', lambda _: {'enabled': True})
    monkeypatch.setattr(service, 'conversation_ai_context', lambda *args: {})
    monkeypatch.setattr(service, 'prepare_pilot_suggestion', lambda **kwargs: {
        'status': 'ok', 'eligible_for_auto': True, 'response_text': 'Bonjour', 'context': {}, 'draft': {'id': 'draft'}})
    monkeypatch.setattr(service, 'resolve_outbound_whatsapp_sender', lambda **kwargs: {'resolved': True, 'number': {}})
    monkeypatch.setattr(service, 'create_outbound_message', lambda **kwargs: {'id': 'outbound'})
    monkeypatch.setattr(service, 'mark_outbound_message_failed', lambda *args: {'id': 'outbound', 'send_status': 'FAILED'})
    monkeypatch.setattr(service, 'log_ai_run', lambda **kwargs: {})

    class Provider:
        def send_message(self, **kwargs):
            pytest.fail('Human took over; must not send')

    monkeypatch.setattr(service, 'get_whatsapp_provider', lambda **kwargs: Provider())
    result = service.process_pilot_inbound_ai(org_id='agency', client_phone='+123', event_key='event')
    assert result['status'] == 'skipped'
    assert result['reason'] == 'ai_mode_changed_before_send'
