from nixie.revisions import content_fingerprint, normalize_revision_text
from nixie.store import Store


def test_normalize_only_leading_markers_and_whitespace():
    assert normalize_revision_text("  [수정] [공지]\t정기 점검\n[2차] ") == "정기점검[2차]"
    assert normalize_revision_text("점검 [미완료") == "점검[미완료"
    assert content_fingerprint("점검", "오전 10시") == content_fingerprint("[공지] 점 검", "오전\n10시")


def test_fingerprint_preserves_meaningful_changes_and_field_boundaries():
    assert content_fingerprint("점검") != content_fingerprint("점검 [취소]")
    assert content_fingerprint("점검", "10시") != content_fingerprint("점검", "[변경] 10시")
    assert content_fingerprint("ab", "c") != content_fingerprint("a", "bc")


def test_marker_only_edit_keeps_one_revision_and_one_notification():
    store = Store(":memory:")

    def notify(notice_id, title, body):
        revision = content_fingerprint(title, body)
        return store.add_notification("notice", title, body, dedupe_key=f"notice:{notice_id}:{revision}")

    title, body = "정기 점검", "오전 10시"
    marked = "[수정] " + title
    assert content_fingerprint(title, body) == content_fingerprint(marked, body)
    original, created = notify("1", title, body)
    assert created
    assert notify("1", marked, body) == (original, False)
    assert [n["title"] for n in store.notifications()] == [title]
    assert store.unread_notifications() == 1
    assert len(store.changes_since(0)) == 1

    assert notify("1", marked, "오전 11시")[1]
    assert notify("2", title, body)[1]
    assert store.unread_notifications() == 3
    assert len(store.changes_since(0)) == 3
