from rio_bot.core.message_provenance import observable_discord_text, split_inline_quotes
from rio_bot.core.recent import RecentMessages
from rio_bot.core.routing import Scope


def test_inline_quotes_are_not_direct_speaker_text():
    direct, quoted = split_inline_quotes(
        "> 다른 사용자의 주장\n> 두 번째 줄\n리오야 이 말이 사실이야?"
    )

    assert direct == "리오야 이 말이 사실이야?"
    assert quoted == "다른 사용자의 주장\n두 번째 줄"


def test_triple_angle_quote_consumes_the_remaining_message():
    direct, quoted = split_inline_quotes("설명할게\n>>> 인용한 원문\n계속된 인용")

    assert direct == "설명할게"
    assert quoted == "인용한 원문\n계속된 인용"


def test_greater_than_without_markdown_spacing_is_preserved():
    direct, quoted = split_inline_quotes("리오야 5>3 이지?")

    assert direct == "리오야 5>3 이지?"
    assert quoted == ""


def test_recent_context_preserves_narration_for_scene_continuity():
    recent = RecentMessages()
    scope = Scope(1, 10, 100)

    recent.add(scope, 1, "사용자", "> 선생은 조용히 웃었다.\n> 제3자의 비밀\n안녕")
    recent.add(scope, 2, "사용자", ">>> 선생은 비밀을 지키기로 마음먹었다.")

    assert [row["content"] for row in recent.context(scope, 3)] == ["> 선생은 조용히 웃었다.\n안녕"]


def test_mixed_private_clause_and_nested_quote_are_excluded():
    assert observable_discord_text("> 계좌를 조사하기로 다짐하며 웃었다.") == ""
    assert observable_discord_text(
        '> 선생은 "비밀을 지킨다. 문을 열었다."라고 생각했다.\n'
        "안녕"
    ) == "안녕"
    assert observable_discord_text(
        "> 선생은 손을 흔들었다. 마음속으로 웃고 싶었다."
    ) == "> 선생은 손을 흔들었다."


def test_sentence_boundaries_inside_quotes_do_not_expose_private_thoughts():
    thought = '선생은 "비밀이다. 문을 열었다."라고 생각했다.'
    shout = '선생은 “거기! 문을 열어!”라고 외쳤다.'
    assert observable_discord_text(f">>> {thought} {shout}") == f"> {shout}"
    assert observable_discord_text(f'>>> 선생은 "비밀이다. 문을 열었다.\n{shout}') == ""


def test_segments_preserve_dialogue_and_scene_order_and_code():
    from rio_bot.core.message_provenance import message_segments

    assert message_segments(
        "> 선생은 웃었다.\n리오야, 왜?\n> 리오는 창밖을 보았다."
    ) == [
        {"kind": "narration", "content": "선생은 웃었다."},
        {"kind": "dialogue", "content": "리오야, 왜?"},
        {"kind": "narration", "content": "리오는 창밖을 보았다."},
    ]
    code = "```text\n> 코드 예시\n```\n5 > 3\n\\> 이스케이프"
    assert message_segments(code) == [{"kind": "dialogue", "content": code}]


def test_narration_only_recent_message_is_retained():
    recent = RecentMessages()
    scope = Scope(1, 10, 100)
    recent.add(scope, 1, "사용자", "> 조용히 웃는다.")
    row, = recent.context(scope, 2)
    assert row["content"] == "> 조용히 웃는다."
    assert row["author_user_id"] == "100"
