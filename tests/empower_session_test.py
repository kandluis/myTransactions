import os
import stat
import tempfile
from empower import PersonalCapital


class TestPersonalCapitalSession:
    def test_save_and_load_session(self):
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            session_file = tmp.name

        try:
            pc_save = PersonalCapital()
            pc_save._csrf = "test_csrf_token"
            pc_save._email = "test@example.com"
            pc_save.session.cookies.set("session_id", "12345")

            pc_save.save_session(session_file)

            assert os.path.exists(session_file)
            mode = stat.S_IMODE(os.stat(session_file).st_mode)
            assert mode == 0o600
            with open(session_file, "r", encoding="utf-8") as f:
                assert '"csrf"' in f.read()

            pc_load = PersonalCapital()
            result = pc_load.load_session(session_file)

            assert result is True
            assert pc_load._csrf == "test_csrf_token"
            assert pc_load._email == "test@example.com"
            assert pc_load.session.cookies.get("session_id") == "12345"

        finally:
            if os.path.exists(session_file):
                os.remove(session_file)

    def test_load_nonexistent_session(self):
        pc = PersonalCapital()
        result = pc.load_session("nonexistent_file.pkl")
        assert result is False

    def test_load_corrupted_session(self):
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            tmp.write(b"not a valid json file")
            session_file = tmp.name

        try:
            pc = PersonalCapital()
            result = pc.load_session(session_file)
            assert result is False
        finally:
            if os.path.exists(session_file):
                os.remove(session_file)
