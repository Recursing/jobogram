from __future__ import annotations

from datetime import datetime, timezone

from src.format import render, render_digest
from src.models import Job, ScoredJob


def test_render_basic_job():
    job = Job(
        source="80k",
        external_id="abc123",
        title="Head of Innovation Lab",
        employer="Climate VC",
        location="Zurich, Switzerland",
        is_remote=False,
        url="https://example.com/jobs/abc?utm_source=80k",
        board_url=None,
        posted_at=datetime(2026, 5, 6, tzinfo=timezone.utc),
        summary="Lead the firm's accelerator across Europe.",
    )
    scored = ScoredJob(
        job=job, score=9, headline="Climate VC innovation lead",
        reason="Strong fit on geo and scope.",
        summary="Own the accelerator portfolio and lead its European partnerships.",
    )
    text, markup = render(scored)

    assert "9/10" in text
    assert "Apply today" not in text
    assert "Head of Innovation Lab" in text
    assert "Climate VC innovation lead" not in text
    assert "Climate VC" in text
    assert "Zurich, Switzerland" in text
    assert "Strong fit" in text
    assert "📝 Own the accelerator portfolio" in text
    assert "💡 <i>Strong fit on geo and scope.</i>" in text
    assert "Lead the firm's accelerator" not in text
    assert "Reply to this message" not in text
    assert markup["inline_keyboard"][0][0]["text"] == "Apply ↗"
    assert markup["inline_keyboard"][0][0]["url"].startswith("https://example.com/jobs/abc")
    labels = [
        button["text"]
        for row in markup["inline_keyboard"]
        for button in row
    ]
    assert "Applied" in labels
    assert "🤔 Maybe" not in labels
    assert "Wrong location" not in labels
    assert "Remind me later" in labels
    assert "No thanks" in labels
    assert len(markup["inline_keyboard"]) == 2
    assert any(button["callback_data"].startswith("fb:") for row in markup["inline_keyboard"] for button in row if "callback_data" in button)


def test_render_handles_missing_fields():
    job = Job(
        source="ea-forum-jobs",
        external_id="post123",
        title="Acme is hiring a strategy lead",
        employer="(EA Forum post)",
        location=None,
        is_remote=None,
        url="https://forum.effectivealtruism.org/posts/abc",
        board_url="https://forum.effectivealtruism.org/posts/abc",
        posted_at=None,
        summary="",
    )
    scored = ScoredJob(job=job, score=6, headline="Strategy lead at Acme", reason="Borderline.")
    text, markup = render(scored)
    assert "6/10" in text
    assert "Worth a look" in text
    assert "🎯" not in text
    assert "Location unspecified" in text
    # board url == url, so we should NOT have a duplicate "Open on board" button
    rows = markup.get("inline_keyboard", [])
    assert len(rows) == 2
    assert len(rows[0]) == 2


def test_render_escapes_html():
    job = Job(
        source="pg",
        external_id="xss1",
        title="Title with <script>alert(1)</script>",
        employer="Acme & Co.",
        location="Zurich",
        is_remote=False,
        url="https://example.com/jobs/xss",
        board_url=None,
        posted_at=None,
        summary="Description with <b>bold</b> and & ampersands.",
    )
    scored = ScoredJob(job=job, score=7, headline=job.title, reason="ok.")
    text, _ = render(scored)
    assert "<script>" not in text
    assert "&lt;script&gt;" in text
    assert "Acme &amp; Co." in text
    assert "Worth a look" not in text
    assert "Apply today" not in text


def test_render_collapses_newlines_to_keep_four_compact_items():
    job = Job(
        source="pg", external_id="compact", title="Role", employer="Acme",
        location="Milan", is_remote=False, url="https://example.com/compact",
        board_url=None, posted_at=None, summary="Copied listing text.",
    )
    scored = ScoredJob(
        job=job, score=8, headline="Impact\nstrategy lead",
        reason="Strong mission fit.\nGood level.",
    )

    text, _ = render(scored)

    assert len(text.splitlines()) == 4
    assert "Role" in text
    assert "Impact strategy lead" not in text
    assert "Strong mission fit. Good level." in text
    assert "Copied listing text" not in text


def test_render_digest_markdown_list():
    job = Job(
        source="pg",
        external_id="digest1",
        title="Head of ESG - Europe",
        employer="Climate Co",
        location="Amsterdam, Netherlands",
        is_remote=False,
        url="https://example.com/jobs/digest1",
        board_url=None,
        posted_at=None,
        summary="Lead ESG.",
    )
    scored = ScoredJob(job=job, score=8, headline=job.title, reason="fit")

    text = render_digest([scored])

    assert text.startswith("*Job Digest this week*")
    assert "1\\." in text
    assert "Head of ESG \\- Europe" in text


def test_digest_links_use_apply_url_and_escape_markdown_targets():
    from dataclasses import replace
    job = Job(source='test', external_id='1', title='R&D [Lead]', employer='Example',
              location=None, is_remote=None, url='https://example.com/jobs/a(b)?x=1&y=2',
              board_url='https://example.com/board', posted_at=None, summary='')
    scored = ScoredJob(job=job, score=8, headline='unused', reason='fit')
    text = render_digest([scored])
    assert r'[R&D \[Lead\]](https://example.com/jobs/a(b\)?x=1&y=2)' in text
    assert 'https://example.com/board' not in text
    fallback = render_digest([replace(scored, job=replace(job, url=''))])
    assert '(https://example.com/board)' in fallback


def test_large_digest_keeps_every_link_within_telegram_limit():
    from src.format import render_digest_messages
    jobs = [ScoredJob(job=Job(
        source='test', external_id=str(i), title='Programme Lead ' * 10,
        employer='Example', location='Europe', is_remote=True,
        url=f'https://example.com/jobs/{i}', board_url=None, posted_at=None, summary='',
    ), score=8, headline='unused', reason='fit') for i in range(50)]
    messages = render_digest_messages(jobs)
    assert len(messages) > 1
    assert all(len(message['text'].encode('utf-16-le')) // 2 <= 4000 for message in messages)
    for i in range(50):
        assert sum(entity.get('url') == f'https://example.com/jobs/{i}'
                   for message in messages for entity in message['entities']) == 1


def test_digest_handles_oversized_unicode_title_and_long_url():
    from src.format import render_digest_messages
    title = '😀' * 2500
    url = 'https://example.com/apply?q=' + 'x' * 5000
    job = Job(source='test', external_id='1', title=title, employer='Example',
              location=None, is_remote=None, url=url, board_url=None, posted_at=None, summary='')
    messages = render_digest_messages([ScoredJob(job, 8, title, 'fit')])
    assert title in ''.join(message['text'] for message in messages)
    for message in messages:
        size = len(message['text'].encode('utf-16-le')) // 2
        assert size <= 4000
        for entity in message['entities']:
            assert 0 <= entity['offset'] < entity['offset'] + entity['length'] <= size
            if entity['type'] == 'text_link':
                assert entity['url'] == url
