"""Approved icon choices and minimal terminal receipts, with no external IO."""
import asyncio
import copy

import pytest

from noti_gateway.config import AgentsCfg
from noti_gateway.models import Notification
from noti_gateway.plugins import agents as A


def process(n, **kwargs):
    cfg = AgentsCfg(sources=[n.source], md_card=True, **kwargs)
    return asyncio.run(A.AgentProcessor(cfg).process(n))


@pytest.mark.parametrize('title', ['任务完成', '任务已完成', '[任务完成]', '✅ DSH 任务完成'])
def test_generic_completion_heading_is_omitted_but_summary_and_originals_remain(title):
    n = Notification(source='dsh', title=title, body='修复已部署，服务正常。', ts=0)
    text = A._md_card(n)
    assert text == '# 🐋 DSH ✅ 01-01 08:00\n\n修复已部署，服务正常。'
    assert n.title == title and n.body == '修复已部署，服务正常。'


@pytest.mark.parametrize('source,icon', [('dsh', '🐋'), ('zcode', '🆉'), ('workbuddy', '🟩')])
@pytest.mark.parametrize('result,status', [
    ('✅ 已批准（单次有效）', '✅'), ('❌ 已拒绝', '❌'),
    ('⚠️ 审批已超时', '❓'), ('状态尚未确认', '❓'),
])
def test_explicit_approval_results_have_exactly_two_headings(source, icon, result, status):
    n = Notification(source=source, title='[审批结果] ' + result,
                     body='多余说明不再显示', fields={'工具': 'synthetic'}, ts=0)
    text = A._md_card(n)
    lines = [line for line in text.splitlines() if line]
    assert len(lines) == 2 and all(line.startswith('# ') for line in lines)
    assert lines[0].startswith(f'# {icon} ') and f' {status} 01-01 08:00' in lines[0]
    assert '[审批结果]' not in text and '多余说明' not in text and '工具' not in text
    assert n.body == '多余说明不再显示' and n.fields == {'工具': 'synthetic'}


@pytest.mark.parametrize('content,status,title', [
    ('[审批结果] ✅ 已批准（单次有效）', '✅', '已批准（单次有效）'),
    ('[审批结果] ❌ 已拒绝', '❌', '已拒绝'),
    ('[审批结果] ⚠️ 审批已超时', '❓', '审批已超时'),
    ('[Approval result] ✅ Answered', '✅', 'Answered'),
    ('[Approval result] Denied', '❌', 'Denied'),
])
def test_dsh_raw_terminal_receipt_is_formatted_without_changing_passive_fields(content, status, title):
    raw = {'msg_type': 0, 'content': content, 'msg_id': 'synthetic', 'msg_seq': 9,
           'event_id': 'synthetic-event'}
    before = copy.deepcopy(raw)
    n = Notification(source='dsh', title='stable-dedup-title', raw_qq=raw, ts=0,
                     meta={'passive': {'msg_id': 'synthetic', 'recv_ts': 123}})
    dedup = n.dedup_key
    process(n)
    assert n.raw_qq['msg_type'] == 2 and 'content' not in n.raw_qq
    assert n.raw_qq['markdown']['content'] == f'# 🐋 DSH {status} 01-01 08:00\n\n# {title}'
    assert {k: n.raw_qq[k] for k in ('msg_id', 'msg_seq', 'event_id')} == {k: before[k] for k in ('msg_id', 'msg_seq', 'event_id')}
    assert raw == before and n.dedup_key == dedup
    assert n.meta == {'passive': {'msg_id': 'synthetic', 'recv_ts': 123}}


@pytest.mark.parametrize('source,raw', [
    ('opencode', {'msg_type': 0, 'content': '[审批结果] ✅ 已批准'}),
    ('zcode', {'msg_type': 0, 'content': '[审批结果] ✅ 已批准'}),
    ('dsh', {'msg_type': 0, 'content': '普通说明：[审批结果] ✅ 已批准'}),
    ('dsh', {'msg_type': 0, 'content': '普通回执'}),
    ('dsh', {'msg_type': 2, 'markdown': {'content': '现有提问卡'}, 'keyboard': {'content': {'rows': []}}}),
    ('dsh', {'msg_type': 0, 'content': '[审批结果] ✅ 已批准', 'keyboard': {'id': 'existing'}}),
])
def test_unrelated_raw_messages_and_real_question_keyboards_are_untouched(source, raw):
    n = Notification(source=source, title='original', raw_qq=raw)
    before = copy.deepcopy(n.to_dict())
    assert process(n).to_dict() == before


def test_disabled_or_excluded_card_sources_leave_raw_results_untouched():
    for cfg in [AgentsCfg(sources=['dsh'], md_card=False),
                AgentsCfg(sources=['dsh'], md_card=True, md_card_sources=['zcode'])]:
        n = Notification(source='dsh', raw_qq={'msg_type': 0, 'content': '[审批结果] ✅ 已批准'})
        before = copy.deepcopy(n.to_dict())
        assert asyncio.run(A.AgentProcessor(cfg).process(n)).to_dict() == before


def test_approval_text_is_escaped_and_kept_on_one_heading_line():
    n = Notification(source='dsh', title='[审批结果] ✅ 已批准\n# 不生成新标题', ts=0)
    text = A._md_card(n)
    assert text.count('\n\n# ') == 1 and len([s for s in text.splitlines() if s]) == 2
    assert '\\# 不生成新标题' in text
