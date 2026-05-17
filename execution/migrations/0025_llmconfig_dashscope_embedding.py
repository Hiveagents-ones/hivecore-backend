"""Switch agent_embedding LLMConfig row from SiliconFlow to DashScope.

Phase B Track C (Section 4.2): DashScope text-embedding-v4 is 2048-dim
qwen-family, V2 implementation testing showed it has the best
separability gap for skill deduplication (gap=-0.035 vs siliconflow
embedding-bge -0.054). The knowledge_embeddings table dimension is
global, so this MUST be deployed alongside a reembed_agents run.
"""
from django.db import migrations


def switch_to_dashscope(apps, schema_editor):
    LLMConfig = apps.get_model('api', 'LLMConfig')
    LLMConfig.objects.filter(purpose='agent_embedding').update(
        provider='dashscope',
        base_url='https://dashscope.aliyuncs.com/compatible-mode/v1',
        model_id='text-embedding-v4',
    )


def switch_back_to_siliconflow(apps, schema_editor):
    LLMConfig = apps.get_model('api', 'LLMConfig')
    LLMConfig.objects.filter(purpose='agent_embedding').update(
        provider='siliconflow',
        base_url='https://api.siliconflow.cn/v1',
        model_id='BAAI/bge-large-zh-v1.5',
    )


class Migration(migrations.Migration):
    dependencies = [
        ('execution', '0024_skillrelease_visibility_and_quality'),
        ('api', '0055_update_persona_help_text'),
    ]

    operations = [
        migrations.RunPython(switch_to_dashscope, switch_back_to_siliconflow),
    ]
