import re
from pathlib import Path

from app.storage.database import connect
from app.x.accounts import Account, list_active_accounts, seed_from_manual_readme, upsert_account

README_PATH = "docs/x_manual/README.md"
_HANDLE_PATTERN = re.compile(r"^-\s*@(\w+)")


def test_seed_from_manual_readme_imports_every_handle_and_is_idempotent():
    conn = connect(":memory:")

    with open(README_PATH, encoding="utf-8") as handle_file:
        lines = handle_file.read().splitlines()
    expected_handles = {
        match.group(1).lower() for line in lines if (match := _HANDLE_PATTERN.match(line))
    }

    first_run = seed_from_manual_readme(conn, README_PATH)
    accounts = list_active_accounts(conn)

    assert first_run == len(accounts)
    assert first_run > 0
    assert {account.handle for account in accounts} == expected_handles

    second_run = seed_from_manual_readme(conn, README_PATH)
    assert second_run == 0
    conn.close()


def test_upsert_account_logs_event_on_insert_and_change_but_not_on_repeat():
    conn = connect(":memory:")
    account = Account(handle="testhandle", categories=["news"], included_reason="test")

    changed = upsert_account(conn, account)
    events_after_insert = conn.execute(
        "SELECT COUNT(*) FROM x_account_events WHERE handle = ?", ("testhandle",)
    ).fetchone()[0]

    assert changed is True
    assert events_after_insert == 1

    same_again = upsert_account(conn, account)
    events_after_repeat = conn.execute(
        "SELECT COUNT(*) FROM x_account_events WHERE handle = ?", ("testhandle",)
    ).fetchone()[0]

    assert same_again is False
    assert events_after_repeat == 1

    changed_account = Account(
        handle="testhandle", categories=["news"], included_reason="test", tier="scan"
    )
    changed_again = upsert_account(conn, changed_account)
    events_after_change = conn.execute(
        "SELECT COUNT(*) FROM x_account_events WHERE handle = ?", ("testhandle",)
    ).fetchone()[0]

    assert changed_again is True
    assert events_after_change == 2
    conn.close()


def test_handle_normalization_treats_variants_as_the_same_account():
    conn = connect(":memory:")

    first = upsert_account(conn, Account(handle="@JuKan05 "))
    second = upsert_account(conn, Account(handle="jukan05"))

    assert first is True
    assert second is False
    assert len(list_active_accounts(conn)) == 1
    conn.close()


def test_seed_parks_removed_handles_and_preserves_provider_ids(tmp_path: Path) -> None:
    conn = connect(":memory:")
    roster = tmp_path / "roster.md"
    roster.write_text("- @keep - [news] - useful\n- @remove - [semis] - useful\n", encoding="utf-8")
    seed_from_manual_readme(conn, roster)
    conn.execute("UPDATE x_accounts SET user_id = 'provider-id' WHERE handle = 'keep'")
    conn.commit()

    roster.write_text("- @keep - [news] - still useful\n", encoding="utf-8")
    changed = seed_from_manual_readme(conn, roster)

    assert changed == 2
    assert [account.handle for account in list_active_accounts(conn)] == ["keep"]
    assert conn.execute(
        "SELECT user_id, included_reason FROM x_accounts WHERE handle = 'keep'"
    ).fetchone() == ("provider-id", "still useful")
    assert (
        conn.execute("SELECT status FROM x_accounts WHERE handle = 'remove'").fetchone()[0]
        == "parked"
    )
    conn.close()


def test_seed_clears_checkpoint_when_reply_tag_is_added(tmp_path: Path) -> None:
    conn = connect(":memory:")
    roster = tmp_path / "roster.md"
    roster.write_text("- @keep - [news] - useful\n", encoding="utf-8")
    seed_from_manual_readme(conn, roster)
    conn.execute("INSERT INTO x_fetch_checkpoints VALUES ('keep', '1', NULL, 'page2')")
    conn.commit()

    roster.write_text("- @keep - [news, no-replies-to-others] - useful\n", encoding="utf-8")
    seed_from_manual_readme(conn, roster)

    assert conn.execute("SELECT COUNT(*) FROM x_fetch_checkpoints").fetchone()[0] == 0
    conn.close()


def test_seed_clears_checkpoint_when_reply_tag_is_removed(tmp_path: Path) -> None:
    conn = connect(":memory:")
    roster = tmp_path / "roster.md"
    roster.write_text("- @keep - [news, No-Replies-To-Others] - useful\n", encoding="utf-8")
    seed_from_manual_readme(conn, roster)
    conn.execute("INSERT INTO x_fetch_checkpoints VALUES ('keep', '1', NULL, 'page2')")
    conn.commit()

    roster.write_text("- @keep - [news] - useful\n", encoding="utf-8")
    seed_from_manual_readme(conn, roster)

    assert conn.execute("SELECT COUNT(*) FROM x_fetch_checkpoints").fetchone()[0] == 0
    conn.close()


def test_seed_keeps_checkpoint_when_other_tags_change(tmp_path: Path) -> None:
    conn = connect(":memory:")
    roster = tmp_path / "roster.md"
    roster.write_text("- @keep - [news] - useful\n", encoding="utf-8")
    seed_from_manual_readme(conn, roster)
    conn.execute("INSERT INTO x_fetch_checkpoints VALUES ('keep', '1', NULL, 'page2')")
    conn.commit()

    roster.write_text("- @keep - [news, semis] - still useful\n", encoding="utf-8")
    seed_from_manual_readme(conn, roster)

    assert conn.execute("SELECT next_token FROM x_fetch_checkpoints").fetchone()[0] == "page2"
    conn.close()


def test_seed_accepts_new_account_already_tagged(tmp_path: Path) -> None:
    conn = connect(":memory:")
    roster = tmp_path / "roster.md"
    roster.write_text("- @fresh - [no-replies-to-others] - useful\n", encoding="utf-8")

    seed_from_manual_readme(conn, roster)

    assert list_active_accounts(conn)[0].categories == ["no-replies-to-others"]
    conn.close()
