"""Two visible heading rows; body syntax never enlarges additional text."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace

import pytest

from noti_gateway.models import Notification
from noti_gateway.plugins._cards import card_body, two_heading_card
from noti_gateway.plugins._question_cards import format_question_card
from noti_gateway.plugins.agents import _md_card
from noti_gateway.plugins.ai import AiPlugin


@pytest.mark.parametrize('body,expected', [
    ('# 正文标题\n内容', '正文标题\n内容'),
    ('## 二级标题\n### 三级标题', '二级标题\n三级标题'),
    ('###### 最深标题 ###\n尾行', '最深标题\n尾行'),
    ('> # 引用标题\n- ## 列表标题', '> 引用标题\n- 列表标题'),
    ('标题\n===\n内容', '标题\n\n内容'),
    ('标题\n---\n内容', '标题\n\n内容'),
    ('> 标题\n> ---\n> 内容', '> 标题\n\n> 内容'),
    ('\\# 字面井号\n普通 **加粗**', '\\# 字面井号\n普通 **加粗**'),
])
def test_body_has_normal_size_without_losing_text(body, expected):
    assert card_body(body) == expected
    card = two_heading_card('🐋', 'DSH', '✅', '会话标题', body, ts=0)
    assert card.split('\n\n', 2)[:2] == ['# 🐋 DSH ✅ 01-01 08:00', '# 会话标题']
    assert card.split('\n\n', 2)[2] == expected


@pytest.mark.parametrize('code', [
    '```python\n# 保留代码注释\nprint(1)\n```',
    '~~~~text\n# 保留代码文本\n~~~\n~~~~',
    '    # 缩进代码\n    print(1)',
    '```python\n# 保留代码与分隔线\n```\n---',
    '- ```python\n  # 列表中的代码\n  ```',
])
def test_code_is_preserved_exactly(code):
    assert card_body(code) == code


@pytest.mark.parametrize('source,title,body,expected', [
    ('dsh', '✅ 任务完成', '通知工程\n\n任务摘要', '通知工程'),
    ('dsh', '🚀 Task started', 'Build project\n\nworkspace', 'Build project'),
    ('zcode', '✅ ZCode 任务完成 09:00:00', '📌 通知工程\n执行摘要', '通知工程'),
    ('workbuddy', '🗂 通知工程', '执行摘要', '通知工程'),
])
def test_existing_session_name_is_promoted_not_duplicated(source, title, body, expected):
    n = Notification(source=source, title=title, body=body, ts=0)
    before = deepcopy(n.to_dict())
    card = _md_card(n)
    assert card.split('\n\n')[1] == '# ' + expected
    assert card.count(expected) == 1
    assert n.to_dict() == before


def test_manual_body_and_directory_are_not_invented_session_names():
    n = Notification(source='dsh', title='手动通知', body='普通首段\n\n正文', ts=0)
    assert _md_card(n).split('\n\n')[1] == '# 手动通知'
    n = Notification(source='zcode', title='操作完成', body='📁 /project\n摘要', ts=0)
    assert _md_card(n).split('\n\n')[1] == '# 操作完成'
    assert '📁 /project' in _md_card(n)


def test_explicit_result_session_context_keeps_both_title_and_decision():
    n = Notification(source='dsh', title='[审批结果] ✅ 已批准（单次有效）',
                     fields={'session_title': '通知工程'}, ts=0)
    card = _md_card(n)
    assert [line for line in card.splitlines() if line] == [
        '# 🐋 DSH ✅ 01-01 08:00', '# 通知工程 · 已批准（单次有效）']


@pytest.mark.parametrize('with_session', [True, False])
def test_question_has_second_heading_and_normal_body_but_original_actions(with_session):
    buttons = [{'id': 'q_custom', 'render_data': {'label': '自定义回答', 'style': 0},
                'action': {'type': 1, 'permission': {'type': 2}, 'data': 'aq:synthetic:c:opaque'}}]
    n = Notification(source='dsh', ts=0, fields={'session_title': '通知工程'} if with_session else {},
                     raw_qq={'msg_type': 2, 'msg_id': 'synthetic', 'msg_seq': 7,
                             'markdown': {'content': '提问：请选择处理方式\n\n# 补充说明\n### 其他条件'},
                             'keyboard': {'content': {'rows': [{'buttons': buttons}]}}})
    original_action = deepcopy(buttons[0]['action'])
    assert format_question_card(n, '🐋', 'DSH')
    text = n.raw_qq['markdown']['content']
    expected = '通知工程' if with_session else '请选择处理方式'
    assert text.split('\n\n')[1] == '# ' + expected
    assert len([line for line in text.splitlines() if line.startswith('#')]) == 2
    assert '补充说明' in text and '其他条件' in text
    assert n.raw_qq['keyboard']['content']['rows'][-1]['buttons'][0]['action'] == original_action
    assert n.raw_qq['msg_id'] == 'synthetic' and n.raw_qq['msg_seq'] == 7


def test_ai_session_title_is_large_question_and_answer_are_normal():
    async def run():
        class Capture:
            async def submit(self, n, **kwargs):
                self.n = n
                return {'queued': True}
        capture = Capture()
        plugin = object.__new__(AiPlugin)
        plugin.ctx = SimpleNamespace(disp=capture)
        assert await plugin._send_answer(['# 回答标题\n正文\n```python\n# 代码原样\n```'], {}, 0,
                                         question='如何处理？', session_name='通知工程')
        text = capture.n.markdown['content']
        assert text.split('\n\n')[1] == '# 通知工程'
        assert '\n\n问题：如何处理？\n\n回答标题\n正文' in text
        assert '```python\n# 代码原样\n```' in text
        assert capture.n.meta['part'] == '1/1'
    asyncio.run(run())
