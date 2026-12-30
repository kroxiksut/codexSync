from pathlib import Path
from unittest.mock import patch

from codexsync import app
from codexsync.chat_directory import Association, ChatDirectory, ChatEntry, ChatKind
from codexsync.session_catalog import SessionState


def test_empty_choice_expands_all_only_for_preview():
    chats = (
        ChatEntry("parent", "sessions/a", SessionState.ACTIVE, ChatKind.TOP_LEVEL, Association.NONE,
                  None, None, None, 2, byte_count=10),
        ChatEntry("child", "sessions/b", SessionState.ARCHIVED, ChatKind.SUB_THREAD, Association.NONE,
                  None, None, None, 2, parent_id="parent", byte_count=20),
        ChatEntry("invalid", "sessions/c", SessionState.INVALID, ChatKind.TOP_LEVEL, Association.NONE,
                  None, None, None, 0, byte_count=100),
    )
    directory = ChatDirectory({}, chats, None)
    with patch.object(app, "build_working_directory", return_value=directory), \
            patch.object(app, "load_config", return_value=object()), \
            patch.object(app, "locate_local_state_dir", return_value=Path("synthetic")), \
            patch.object(app, "read_thread_placements", return_value=None):
        preview = app.build_working_set(Path("config.toml"), include_all_when_empty=True)
        ordinary = app.build_working_set(Path("config.toml"))
    assert preview.is_empty
    assert preview.chat_count == 2 and preview.total_bytes == 30
    assert not preview.unresolved
    assert ordinary.chat_count == 0 and not ordinary.session_hashes
