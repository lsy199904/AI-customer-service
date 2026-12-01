"""Provider thinking options must use the selected wire format without changing old defaults."""
import pytest
from app.core import thinking_options,Settings


def test_legacy_default(monkeypatch):
    monkeypatch.delenv('MODEL_THINKING_FORMAT',raising=False)
    monkeypatch.delenv('MODEL_DISABLE_THINKING',raising=False)
    assert thinking_options('Qwen/Qwen3-32B')=={'extra_body':{'chat_template_kwargs':{'enable_thinking':False}}}
    assert thinking_options('another-model')=={}


def test_siliconflow_top_level(monkeypatch):
    monkeypatch.setenv('MODEL_THINKING_FORMAT','enable_thinking')
    monkeypatch.setenv('MODEL_DISABLE_THINKING','true')
    assert thinking_options('Qwen/Qwen3-32B')=={'extra_body':{'enable_thinking':False}}


def test_disabled_or_unsupported_does_not_send_parameters(monkeypatch):
    for config in ({'MODEL_THINKING_FORMAT':'none','MODEL_DISABLE_THINKING':'true'},
                   {'MODEL_THINKING_FORMAT':'enable_thinking','MODEL_DISABLE_THINKING':'false'}):
        for key,value in config.items():monkeypatch.setenv(key,value)
        assert thinking_options('Qwen/Qwen3-32B')=={}


def test_invalid_format_fails_before_request(monkeypatch):
    monkeypatch.setenv('MODEL_THINKING_FORMAT','typo')
    with pytest.raises(ValueError):thinking_options('Qwen/Qwen3-32B')
    with pytest.raises(ValueError):Settings(secret='x'*40).validate()


def test_role_overrides_preserve_shared_gateway_and_select_wire_format(monkeypatch):
    config = Settings(model='legacy-model', model_url='https://api.example.com/v1', model_key='shared-key')
    monkeypatch.setenv('UNDERSTANDING_MODEL_NAME', 'flash-model')
    monkeypatch.setenv('UNDERSTANDING_MODEL_THINKING_FORMAT', 'none')
    monkeypatch.setenv('IMAGE_MODEL_NAME', 'image-planner')
    monkeypatch.setenv('EVIDENCE_MODEL_NAME', 'evidence-judge')
    monkeypatch.setenv('ANSWER_MODEL_NAME', 'answer-model')
    assert config.model_connection('query_context') == ('flash-model', config.model_url, config.model_key)
    assert config.model_connection('image_policy')[0] == 'image-planner'
    assert config.model_connection('evidence_selection')[0] == 'evidence-judge'
    assert config.model_connection('answer')[0] == 'answer-model'
    assert thinking_options('flash-model', 'query_context') == {}


def test_role_gateway_requires_its_own_key(monkeypatch):
    config = Settings(model_url='https://api.example.com/v1', model_key='shared-key')
    monkeypatch.setenv('IMAGE_MODEL_BASE_URL', 'https://other.example.com/v1')
    with pytest.raises(ValueError, match='IMAGE_MODEL_API_KEY'):
        config.model_connection('image_policy')
    monkeypatch.setenv('IMAGE_MODEL_API_KEY', 'separate-key')
    assert config.model_connection('image_policy')[2] == 'separate-key'


@pytest.mark.parametrize('purpose_name,prefix', [
    ('query_context', 'UNDERSTANDING'),
    ('image_policy', 'IMAGE'),
    ('evidence_selection', 'EVIDENCE'),
    ('answer', 'ANSWER'),
])
def test_completion_routes_to_configured_model(monkeypatch, purpose_name, prefix):
    from unittest.mock import Mock
    import langchain.chat_models
    from app.core import Model
    from app.cost_metrics import purpose

    monkeypatch.setenv(prefix + '_MODEL_NAME', 'configured-model')
    factory = Mock()
    factory.return_value.invoke.return_value.content = 'OK'
    factory.return_value.invoke.return_value.usage_metadata = None
    factory.return_value.invoke.return_value.response_metadata = {}
    monkeypatch.setattr(langchain.chat_models, 'init_chat_model', factory)
    config = Settings(model='legacy-model', model_key='shared-key', model_url='https://api.example.com/v1')
    with purpose(purpose_name):
        assert Model(config).complete([{'role': 'user', 'content': '连通性测试'}]) == 'OK'
    assert factory.call_args.args == ('configured-model',)
    assert factory.call_args.kwargs['base_url'] == config.model_url
