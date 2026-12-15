"""Regression tests for KineticConfigManager.get_active_config's environment scoping.

Covers the bug where an explicitly-named environment with zero or multiple
recorded sessions would silently fall back to prompt_for_env()'s global
"last active" pointer instead of staying scoped to the requested environment.
"""

import os
import sys
import unittest
from unittest.mock import patch

from kinetic_devops import auth as auth_mod
from kinetic_devops.auth import (
    REUSE_ALWAYS,
    REUSE_ASK,
    REUSE_NEVER,
    SESSION_ACTIVE,
    SESSION_EXPIRED,
    SESSION_MISSING,
    SESSION_RENEWABLE,
    SESSION_UNKNOWN,
    KineticConfigManager,
    SessionResolutionError,
    reuse_policy,
)


def _bare_manager() -> KineticConfigManager:
    """Construct a KineticConfigManager without running __init__ (which
    touches the keyring for salt derivation)."""
    return KineticConfigManager.__new__(KineticConfigManager)


class TestGetActiveConfigScoping(unittest.TestCase):
    def setUp(self) -> None:
        os.environ.pop("KIN_USER", None)
        os.environ.pop("KIN_REUSE", None)
        # Default both streams to non-interactive so the "fails closed"
        # tests exercise that branch regardless of whether this suite
        # happens to run attached to a real terminal. The two interactive
        # tests override these explicitly within their own `with` blocks.
        self._stdin_isatty_patch = patch.object(sys.stdin, "isatty", return_value=False)
        self._stdout_isatty_patch = patch.object(sys.stdout, "isatty", return_value=False)
        # Every recorded session counts as usable here (never reads the real keyring); expired sessions are
        # covered by TestReuseAndExpiredSessions.
        self._state_patch = patch.object(KineticConfigManager, "_session_state", return_value=SESSION_ACTIVE)
        self._stdin_isatty_patch.start()
        self._stdout_isatty_patch.start()
        self._state_patch.start()

    def tearDown(self) -> None:
        os.environ.pop("KIN_USER", None)
        self._stdin_isatty_patch.stop()
        self._stdout_isatty_patch.stop()
        self._state_patch.stop()

    def test_explicit_env_single_session_resolves_without_prompting(self):
        mgr = _bare_manager()
        servers = {
            "pilot": {
                "url": "https://pilot.example",
                "api_key": "key",
                "company": "ACME",
                "companies": "ACME",
                "sessions": ["alice"],
            }
        }
        with patch.object(mgr, "_get_server_dict", return_value=servers), \
             patch.object(mgr, "_get_token_key", return_value="slot"), \
             patch.object(mgr, "_get_token_meta", return_value={"_is_valid": True, "AccessToken": "tok"}), \
             patch.object(mgr, "prompt_for_env") as mock_prompt:
            result = mgr.get_active_config("pilot", fields=("url", "token", "api_key", "company", "nickname"))

        mock_prompt.assert_not_called()
        self.assertEqual(result[3], "ACME")
        self.assertEqual(result[4], "pilot")

    def test_empty_company_list_is_a_session_resolution_error(self):
        """Review finding #13: no company given and none configured raised IndexError."""
        mgr = _bare_manager()
        for companies in ("", " , ", None):
            servers = {"pilot": {"url": "https://pilot.example", "api_key": "key", "companies": companies,
                                 "sessions": ["alice"]}}
            with patch.object(mgr, "_get_server_dict", return_value=servers), \
                 patch.object(mgr, "_get_token_key", return_value="slot"), \
                 patch.object(mgr, "_get_token_meta", return_value={"_is_valid": True, "AccessToken": "tok"}):
                with self.assertRaises(SessionResolutionError) as ctx:
                    mgr.get_active_config("pilot", fields=("company",))
            self.assertIn("no companies configured", str(ctx.exception))

    def test_legacy_company_field_still_resolves(self):
        mgr = _bare_manager()
        servers = {"pilot": {"url": "https://pilot.example", "api_key": "key", "company": "ACME", "sessions": ["alice"]}}
        with patch.object(mgr, "_get_server_dict", return_value=servers), \
             patch.object(mgr, "_get_token_key", return_value="slot"), \
             patch.object(mgr, "_get_token_meta", return_value={"_is_valid": True, "AccessToken": "tok"}):
            (company,) = mgr.get_active_config("pilot", fields=("company",))
        self.assertEqual(company, "ACME")

    def test_explicit_env_zero_sessions_fails_closed_without_drifting(self):
        mgr = _bare_manager()
        servers = {"pilot": {"url": "https://pilot.example", "api_key": "key", "companies": "ACME", "sessions": []}}
        with patch.object(mgr, "_get_server_dict", return_value=servers), \
             patch.object(mgr, "prompt_for_env") as mock_prompt:
            with self.assertRaises(SessionResolutionError) as ctx:
                mgr.get_active_config("pilot", fields=("url", "token"))

        mock_prompt.assert_not_called()
        self.assertIn("pilot", str(ctx.exception))
        self.assertIn("no sessions recorded", str(ctx.exception))

    def test_explicit_env_multiple_sessions_fails_closed_without_drifting(self):
        mgr = _bare_manager()
        servers = {
            "pilot": {"url": "https://pilot.example", "api_key": "key", "companies": "ACME", "sessions": ["alice", "bob"]}
        }
        with patch.object(mgr, "_get_server_dict", return_value=servers), \
             patch.object(mgr, "prompt_for_env") as mock_prompt:
            with self.assertRaises(SessionResolutionError) as ctx:
                mgr.get_active_config("pilot", fields=("url", "token"))

        mock_prompt.assert_not_called()
        self.assertIn("multiple sessions recorded", str(ctx.exception))
        # Must not leak the actual usernames into the error message.
        self.assertNotIn("alice", str(ctx.exception))
        self.assertNotIn("bob", str(ctx.exception))

    def test_explicit_env_zero_sessions_interactive_prompts_scoped_login(self):
        """Interactive + no sessions: prompt for a new login scoped to the
        named environment, never fall back to the global picker."""
        mgr = _bare_manager()
        servers = {"pilot": {"url": "https://pilot.example", "api_key": "key", "companies": "ACME", "sessions": []}}
        with patch.object(mgr, "_get_server_dict", return_value=servers), \
             patch.object(mgr, "_select_session_for_env", return_value=("newuser", "ACME")) as mock_select, \
             patch.object(mgr, "_get_token_key", return_value="slot"), \
             patch.object(mgr, "_get_token_meta", return_value=None), \
             patch.object(mgr, "_fetch_token_kinetic", return_value="tok"), \
             patch.object(sys.stdin, "isatty", return_value=True), \
             patch.object(sys.stdout, "isatty", return_value=True), \
             patch.object(mgr, "prompt_for_env") as mock_prompt:
            mgr.get_active_config("pilot", fields=("url", "nickname"))

        mock_prompt.assert_not_called()
        mock_select.assert_called_once_with("pilot", servers["pilot"], preferred_company="")

    def test_explicit_company_survives_interactive_session_prompt(self):
        """An explicitly-supplied company (e.g. via --company, arriving as
        the 3rd element of a tuple context) must not be overwritten by the
        interactive session-selection prompt for an ambiguous session."""
        mgr = _bare_manager()
        servers = {
            "pilot": {"url": "https://pilot.example", "api_key": "key", "companies": "ACME,OTHER", "sessions": []}
        }
        with patch.object(mgr, "_get_server_dict", return_value=servers), \
             patch.object(mgr, "_select_session_for_env", return_value=("newuser", "ACME")) as mock_select, \
             patch.object(mgr, "_get_token_key", return_value="slot"), \
             patch.object(mgr, "_get_token_meta", return_value=None), \
             patch.object(mgr, "_fetch_token_kinetic", return_value="tok"), \
             patch.object(sys.stdin, "isatty", return_value=True), \
             patch.object(sys.stdout, "isatty", return_value=True):
            result = mgr.get_active_config(("pilot", "", "ACME"), fields=("company",))

        mock_select.assert_called_once_with("pilot", servers["pilot"], preferred_company="ACME")
        self.assertEqual(result, ("ACME",))

    def test_explicit_env_multiple_sessions_interactive_prompts_scoped_pick(self):
        """Interactive + multiple sessions: prompt to pick among THIS
        environment's sessions, never fall back to the global picker."""
        mgr = _bare_manager()
        servers = {
            "pilot": {"url": "https://pilot.example", "api_key": "key", "companies": "ACME", "sessions": ["alice", "bob"]}
        }
        with patch.object(mgr, "_get_server_dict", return_value=servers), \
             patch.object(mgr, "_select_session_for_env", return_value=("bob", "ACME")) as mock_select, \
             patch.object(mgr, "_get_token_key", return_value="slot"), \
             patch.object(mgr, "_get_token_meta", return_value={"_is_valid": True, "AccessToken": "tok"}), \
             patch.object(sys.stdin, "isatty", return_value=True), \
             patch.object(sys.stdout, "isatty", return_value=True), \
             patch.object(mgr, "prompt_for_env") as mock_prompt:
            result = mgr.get_active_config("pilot", fields=("url", "nickname"))

        mock_prompt.assert_not_called()
        mock_select.assert_called_once_with("pilot", servers["pilot"], preferred_company="")
        self.assertEqual(result[1], "pilot")

    def test_kin_user_env_var_disambiguates_without_raising(self):
        mgr = _bare_manager()
        servers = {
            "pilot": {
                "url": "https://pilot.example",
                "api_key": "key",
                "company": "ACME",
                "companies": "ACME",
                "sessions": ["alice", "bob"],
            }
        }
        os.environ["KIN_USER"] = "bob"
        with patch.object(mgr, "_get_server_dict", return_value=servers), \
             patch.object(mgr, "_get_token_key", return_value="slot"), \
             patch.object(mgr, "_get_token_meta", return_value={"_is_valid": True, "AccessToken": "tok"}), \
             patch.object(mgr, "prompt_for_env") as mock_prompt:
            result = mgr.get_active_config("pilot", fields=("url", "nickname"))

        mock_prompt.assert_not_called()
        self.assertEqual(result[1], "pilot")

    def test_explicit_user_in_context_wins_over_kin_user(self):
        mgr = _bare_manager()
        servers = {
            "pilot": {
                "url": "https://pilot.example",
                "api_key": "key",
                "company": "ACME",
                "companies": "ACME",
                "sessions": ["alice", "bob"],
            }
        }
        os.environ["KIN_USER"] = "bob"
        with patch.object(mgr, "_get_server_dict", return_value=servers), \
             patch.object(mgr, "_get_token_key", return_value="slot") as mock_token_key, \
             patch.object(mgr, "_get_token_meta", return_value={"_is_valid": True, "AccessToken": "tok"}), \
             patch.object(mgr, "prompt_for_env") as mock_prompt:
            mgr.get_active_config(("pilot", "alice"), fields=("url",))

        mock_prompt.assert_not_called()
        mock_token_key.assert_called_once_with("pilot", "alice", "key")

    def test_no_env_name_falls_back_to_global_last_active(self):
        """The only path allowed to resolve a different environment than asked
        for is the one where no environment name was given at all.

        Every real caller (use(), KineticBaseClient.__init__, the CLI
        scripts) already calls prompt_for_env() itself before ever invoking
        get_active_config() with an empty context, so this exercises the
        branch directly rather than through a realistic caller.
        """
        mgr = _bare_manager()
        # Registered under the empty-string key so _find_env can still
        # resolve a cfg with a falsy env_name, reaching the fallback branch.
        # Two sessions (not one) so the initial resolution attempt can't take
        # the single-session auto-pick shortcut either -- it must go through
        # prompt_for_env(). "someone" needs to already be a recorded session
        # so the downstream cached-token reuse check succeeds without
        # triggering an interactive token fetch.
        servers = {"": {"url": "https://fallback.example", "api_key": "key", "companies": "ACME", "sessions": ["someone", "other"]}}
        with patch.object(mgr, "_get_server_dict", return_value=servers), \
             patch.object(mgr, "prompt_for_env", return_value=("", "someone", "ACME")) as mock_prompt, \
             patch.object(mgr, "_get_token_key", return_value="slot"), \
             patch.object(mgr, "_get_token_meta", return_value={"_is_valid": True, "AccessToken": "tok"}):
            result = mgr.get_active_config("", fields=("url",))

        mock_prompt.assert_called_once()
        self.assertEqual(result, ("https://fallback.example",))


def _tty(on: bool):
    """Patch both streams' isatty (a terminal needs both, as in auth._has_terminal)."""
    return _Both(patch.object(sys.stdin, "isatty", return_value=on), patch.object(sys.stdout, "isatty", return_value=on))


class _Both:
    def __init__(self, *patches):
        self.patches = patches

    def __enter__(self):
        for p in self.patches:
            p.start()

    def __exit__(self, *exc):
        for p in reversed(self.patches):
            p.stop()


def _states(mapping):
    """_session_state stand-in (patched on the class): state by user ID, default active."""
    return lambda self, env, cfg, user: mapping.get(user, SESSION_ACTIVE)


class TestReuseAndExpiredSessions(unittest.TestCase):
    """KIN_REUSE (unset = ask in a terminal, 1 = always, 0 = never) and expired sessions being skipped/pruned."""

    PROD = {"prod": {"url": "https://prod.example", "api_key": "key", "companies": "ACME", "sessions": ["alice"]}}

    def setUp(self) -> None:
        for var in ("KIN_USER", "KIN_REUSE"):
            os.environ.pop(var, None)

    def tearDown(self) -> None:
        for var in ("KIN_USER", "KIN_REUSE"):
            os.environ.pop(var, None)

    # --- reuse_policy ---------------------------------------------------------------------------------------

    def test_reuse_policy_values(self):
        for value, expected in ((None, REUSE_ASK), ("", REUSE_ASK), ("1", REUSE_ALWAYS), (" 0 ", REUSE_NEVER)):
            if value is None:
                os.environ.pop("KIN_REUSE", None)
            else:
                os.environ["KIN_REUSE"] = value
            self.assertEqual(reuse_policy(), expected, value)

    def test_reuse_policy_rejects_other_values_with_a_warning(self):
        for value in ("true", "yes", "2", "false"):
            os.environ["KIN_REUSE"] = value
            with patch.object(sys, "stderr") as err:
                self.assertEqual(reuse_policy(), REUSE_ASK, value)
            self.assertIn("KIN_REUSE must be 0 or 1", "".join(c.args[0] for c in err.write.call_args_list))

    # --- named environment, one session (use prod) ----------------------------------------------------------

    def _resolve_prod(self, states=None, answers=(), tty=True, context="prod"):
        mgr = _bare_manager()
        servers = {k: dict(v) for k, v in self.PROD.items()}
        with patch.object(mgr, "_get_server_dict", return_value=servers), \
             patch.object(KineticConfigManager, "_session_state", _states(states or {})), \
             patch.object(mgr, "_get_token_key", return_value="slot") as token_key, \
             patch.object(mgr, "_get_token_meta", return_value={"_is_valid": True, "AccessToken": "tok"}), \
             patch.object(mgr, "_select_session_for_env", return_value=("bob", "ACME")) as picker, \
             patch.object(mgr, "_fetch_token_kinetic", return_value="tok"), \
             patch("builtins.input", side_effect=list(answers)) as ask, \
             patch("builtins.print"), \
             _tty(tty):
            mgr.get_active_config(context, fields=("url",))
        return token_key, picker, ask

    def test_named_env_single_session_asks_in_a_terminal(self):
        token_key, picker, ask = self._resolve_prod(answers=[""])
        self.assertIn("Reuse session 'alice' for prod?", ask.call_args.args[0])
        picker.assert_not_called()
        token_key.assert_called_with("prod", "alice", "key")

    def test_named_env_single_session_declined_goes_to_the_picker(self):
        token_key, picker, _ = self._resolve_prod(answers=["n"])
        picker.assert_called_once()
        token_key.assert_called_with("prod", "bob", "key")

    def test_named_env_single_session_kin_reuse_1_does_not_ask(self):
        os.environ["KIN_REUSE"] = "1"
        token_key, picker, ask = self._resolve_prod()
        ask.assert_not_called()
        picker.assert_not_called()
        token_key.assert_called_with("prod", "alice", "key")

    def test_named_env_single_session_without_terminal_reuses_as_before(self):
        token_key, _, ask = self._resolve_prod(tty=False)
        ask.assert_not_called()
        token_key.assert_called_with("prod", "alice", "key")

    def test_named_env_kin_reuse_0_picks_in_a_terminal(self):
        os.environ["KIN_REUSE"] = "0"
        _, picker, ask = self._resolve_prod()
        ask.assert_not_called()
        picker.assert_called_once()

    def test_named_env_kin_reuse_0_fails_closed_without_terminal(self):
        os.environ["KIN_REUSE"] = "0"
        with self.assertRaises(SessionResolutionError) as ctx:
            self._resolve_prod(tty=False)
        self.assertIn("KIN_REUSE=0", str(ctx.exception))
        self.assertNotIn("alice", str(ctx.exception))

    def test_kin_user_is_an_explicit_choice_and_never_asks(self):
        os.environ["KIN_USER"] = "alice"
        token_key, picker, ask = self._resolve_prod()
        ask.assert_not_called()
        picker.assert_not_called()
        token_key.assert_called_with("prod", "alice", "key")

    # --- expired sessions don't count ------------------------------------------------------------------------

    def test_expired_sessions_dont_make_it_ambiguous(self):
        """Two recorded, one expired: the usable one is used (no 'multiple sessions' failure)."""
        self.PROD = {"prod": dict(self.PROD["prod"], sessions=["old", "alice"])}
        token_key, _, _ = self._resolve_prod(states={"old": SESSION_EXPIRED}, tty=False)
        token_key.assert_called_with("prod", "alice", "key")

    def test_only_expired_sessions_fails_closed_with_a_prune_hint(self):
        with self.assertRaises(SessionResolutionError) as ctx:
            self._resolve_prod(states={"alice": SESSION_EXPIRED}, tty=False)
        self.assertIn("no usable sessions recorded (1 expired", str(ctx.exception))
        self.assertIn("prune-sessions", str(ctx.exception))
        self.assertNotIn("alice", str(ctx.exception))

    def test_picker_hides_expired_sessions(self):
        mgr = _bare_manager()
        cfg = {"sessions": ["old", "bob"], "companies": "ACME"}
        with patch.object(KineticConfigManager, "_session_state", _states({"old": SESSION_MISSING})), \
             patch("builtins.input", side_effect=["1"]), patch("builtins.print") as out, \
             patch.object(mgr, "set_current_company"):
            got = mgr._select_session_for_env("prod", cfg)
        self.assertEqual(got, ("bob", "ACME"))
        printed = " ".join(str(c.args[0]) for c in out.call_args_list if c.args)
        self.assertIn("1 expired session(s) for prod not shown", printed)
        self.assertNotIn("old", printed)

    # --- _session_state -------------------------------------------------------------------------------------

    def _state(self, meta, entry="raw"):
        mgr = _bare_manager()
        with patch.object(mgr, "_get_token_key", return_value="slot"), \
             patch.object(mgr, "_get_token_meta", return_value=meta), \
             patch.object(auth_mod.idp, "read_token_entry", return_value=entry):
            return mgr._session_state("prod", {"api_key": "key"}, "alice")

    def test_session_state(self):
        cases = [
            ({"_is_valid": True, "AccessToken": "t"}, SESSION_ACTIVE),
            ({"_is_valid": False, "auth_method": "idp", "refresh_token": "r"}, SESSION_RENEWABLE),
            ({"_is_valid": False, "auth_method": "idp", "refresh_token": ""}, SESSION_EXPIRED),
            ({"_is_valid": False}, SESSION_EXPIRED),   # password session: needs the password again
            ({"_is_valid": False, "_tokens_locked": True, "_tokens_unreadable": True}, SESSION_UNKNOWN),
            ({"_is_valid": False, "_chunks_missing": True}, SESSION_UNKNOWN),
        ]
        for meta, expected in cases:
            self.assertEqual(self._state(meta), expected, meta)

    def test_session_state_without_meta(self):
        self.assertEqual(self._state(None, entry=None), SESSION_MISSING)
        self.assertEqual(self._state(None, entry="encrypted-blob"), SESSION_UNKNOWN)   # vault locked

    def test_session_state_keyring_error_is_unknown(self):
        mgr = _bare_manager()
        with patch.object(mgr, "_get_token_key", return_value="slot"), \
             patch.object(mgr, "_get_token_meta", side_effect=OSError("keyring unavailable")):
            self.assertEqual(mgr._session_state("prod", {"api_key": "key"}, "alice"), SESSION_UNKNOWN)

    # --- prompt_for_env quick-connect -----------------------------------------------------------------------

    def _quick_connect(self, answers=(), tty=True):
        mgr = _bare_manager()
        servers = {"prod": {"url": "https://prod.example", "api_key": "key", "companies": "ACME",
                            "sessions": ["alice"]}}
        meta = {"_is_valid": True, "env_name": "prod", "user_id": "alice", "current_company": "ACME"}
        with patch.object(auth_mod, "keyring") as kr, \
             patch.object(mgr, "_get_server_dict", return_value=servers), \
             patch.object(mgr, "_get_token_key", return_value="prod-alice-abc"), \
             patch.object(mgr, "_get_token_meta", return_value=meta), \
             patch.object(mgr, "_select_session_for_env", return_value=("bob", "ACME")) as picker, \
             patch("builtins.input", side_effect=list(answers)) as ask, \
             patch("builtins.print"), \
             _tty(tty):
            kr.get_password.return_value = "prod-alice-abc"
            got = mgr.prompt_for_env()
        return got, picker, ask

    def test_quick_connect_asks_in_a_terminal(self):
        got, picker, ask = self._quick_connect(answers=["y"])
        self.assertEqual(got, ("prod", "alice", "ACME"))
        self.assertIn("Reuse this session?", ask.call_args.args[0])
        picker.assert_not_called()

    def test_quick_connect_declined_shows_the_environment_menu(self):
        got, picker, ask = self._quick_connect(answers=["n", "1"])
        self.assertEqual(got, ("prod", "bob", "ACME"))
        self.assertEqual(ask.call_count, 2)
        picker.assert_called_once()

    def test_quick_connect_kin_reuse_1_does_not_ask(self):
        os.environ["KIN_REUSE"] = "1"
        got, _, ask = self._quick_connect()
        self.assertEqual(got, ("prod", "alice", "ACME"))
        ask.assert_not_called()

    def test_quick_connect_without_terminal_reuses_as_before(self):
        got, _, ask = self._quick_connect(tty=False)
        self.assertEqual(got, ("prod", "alice", "ACME"))
        ask.assert_not_called()

    def test_quick_connect_kin_reuse_0_skips_the_last_session(self):
        os.environ["KIN_REUSE"] = "0"
        got, picker, ask = self._quick_connect(answers=["1"])
        self.assertEqual(got, ("prod", "bob", "ACME"))
        self.assertIn("Selection", ask.call_args.args[0])
        picker.assert_called_once()

    def test_environment_menu_without_terminal_raises_instead_of_reading_eof(self):
        os.environ["KIN_REUSE"] = "0"
        with self.assertRaises(SessionResolutionError) as ctx:
            self._quick_connect(tty=False)
        self.assertIn("Name the environment", str(ctx.exception))
        self.assertIn("KIN_REUSE=0", str(ctx.exception))

    # --- prune_sessions -------------------------------------------------------------------------------------

    def _prune(self, states, recheck=None, answers=(), tty=True, pointer="", delete_effect=None, **kw):
        mgr = _bare_manager()
        servers = {"prod": {"api_key": "key", "sessions": ["alice", "old", "gone", "locked"]},
                   "pilot": {"api_key": "key2", "sessions": ["carol"]}}
        calls = {}

        def state(self_, env, cfg, user):
            calls[user] = calls.get(user, 0) + 1
            if recheck and calls[user] > 1 and user in recheck:
                return recheck[user]
            return states.get(user, SESSION_ACTIVE)

        with patch.object(auth_mod, "keyring") as kr, \
             patch.object(mgr, "_get_server_dict", return_value=servers), \
             patch.object(mgr, "_save_server_dict") as save, \
             patch.object(mgr, "_vault_pass_if_known", return_value=None), \
             patch.object(KineticConfigManager, "_session_state", state), \
             patch.object(mgr, "_get_token_key", side_effect=lambda env, user, key: f"{env}-{user}"), \
             patch.object(auth_mod.idp, "delete_session", return_value=True, side_effect=delete_effect) as delete, \
             patch("builtins.input", side_effect=list(answers)), \
             patch("builtins.print"), \
             _tty(tty):
            kr.get_password.return_value = pointer
            removed = mgr.prune_sessions(**kw)
        return removed, servers, save, delete, kr

    STALE = {"old": SESSION_EXPIRED, "gone": SESSION_MISSING, "locked": SESSION_UNKNOWN}

    def test_prune_removes_only_expired_and_missing(self):
        removed, servers, save, delete, kr = self._prune(self.STALE, answers=["y"], pointer="prod-old")
        self.assertEqual(removed, 2)
        self.assertEqual(servers["prod"]["sessions"], ["alice", "locked"])
        self.assertEqual(servers["pilot"]["sessions"], ["carol"])
        self.assertEqual({c.args[0] for c in delete.call_args_list}, {"prod-old", "prod-gone"})
        save.assert_called_once()
        kr.delete_password.assert_called_once_with("KineticSDK", "LAST_GLOBAL_SESSION")

    def test_prune_keeps_the_pointer_when_it_names_a_kept_session(self):
        _, _, _, _, kr = self._prune(self.STALE, answers=["y"], pointer="prod-alice")
        kr.delete_password.assert_not_called()

    def test_prune_dry_run_changes_nothing(self):
        removed, servers, save, delete, _ = self._prune(self.STALE, dry_run=True)
        self.assertEqual(removed, 0)
        self.assertEqual(len(servers["prod"]["sessions"]), 4)
        save.assert_not_called()
        delete.assert_not_called()

    def test_prune_declined_changes_nothing(self):
        removed, _, save, delete, _ = self._prune(self.STALE, answers=["n"])
        self.assertEqual(removed, 0)
        save.assert_not_called()
        delete.assert_not_called()

    def test_prune_without_terminal_needs_yes(self):
        with self.assertRaises(SessionResolutionError):
            self._prune(self.STALE, tty=False)
        removed, _, _, _, _ = self._prune(self.STALE, tty=False, assume_yes=True)
        self.assertEqual(removed, 2)

    def test_prune_keeps_a_session_renewed_meanwhile(self):
        removed, servers, _, delete, _ = self._prune(self.STALE, recheck={"old": SESSION_ACTIVE}, answers=["y"])
        self.assertEqual(removed, 1)
        self.assertIn("old", servers["prod"]["sessions"])
        self.assertEqual([c.args[0] for c in delete.call_args_list], ["prod-gone"])

    def test_prune_one_environment(self):
        removed, servers, _, _, _ = self._prune({"carol": SESSION_EXPIRED, **self.STALE}, answers=["y"],
                                                 env_name="PILOT")
        self.assertEqual(removed, 1)
        self.assertEqual(servers["pilot"]["sessions"], [])
        self.assertEqual(len(servers["prod"]["sessions"]), 4)

    def test_prune_busy_session_stays_listed(self):
        """A session another process holds (delete_session raises IdPError) stays listed, to prune later."""
        busy = auth_mod.idp.IdPError("busy")
        removed, servers, save, _, _ = self._prune({"old": SESSION_EXPIRED}, answers=["y"], delete_effect=busy)
        self.assertEqual(removed, 0)
        self.assertIn("old", servers["prod"]["sessions"])
        save.assert_called_once()

    def test_prune_nothing_to_do(self):
        removed, _, save, _, _ = self._prune({})
        self.assertEqual(removed, 0)
        save.assert_not_called()


class TestFetchTokenNonInteractive(unittest.TestCase):
    """_fetch_token_kinetic must fail fast without a terminal: getpass reads the Windows console
    directly, so a background run with an expired token otherwise blocks forever."""

    def _ctx(self):
        return {"url": "https://pilot.example", "api_key": "key", "user_id": "alice",
                "token_slot": "slot", "nickname": "pilot", "company": "ACME"}

    def test_no_terminal_raises_with_renew_hint_and_never_prompts(self):
        mgr = _bare_manager()
        with patch.object(sys.stdin, "isatty", return_value=False), \
             patch.object(sys.stdout, "isatty", return_value=False), \
             patch("kinetic_devops.auth.getpass.getpass") as mock_getpass, \
             patch("builtins.input") as mock_input:
            with self.assertRaises(RuntimeError) as ctx:
                mgr._fetch_token_kinetic(self._ctx())
        mock_getpass.assert_not_called()
        mock_input.assert_not_called()
        self.assertIn("kinetic_devops.auth renew pilot", str(ctx.exception))

    def test_stdin_redirected_with_console_stdout_still_raises(self):
        """`$null | python ...` keeps stdout on the console; the prompt would still hang."""
        mgr = _bare_manager()
        with patch.object(sys.stdin, "isatty", return_value=False), \
             patch.object(sys.stdout, "isatty", return_value=True), \
             patch("kinetic_devops.auth.getpass.getpass") as mock_getpass:
            with self.assertRaises(RuntimeError):
                mgr._fetch_token_kinetic(self._ctx())
        mock_getpass.assert_not_called()


    def test_piped_stdout_with_a_terminal_on_stdin_still_prompts(self):
        """`... | tee log`: stdout isn't a terminal, but a person can still answer the prompt."""
        mgr = _bare_manager()
        with patch.object(sys.stdin, "isatty", return_value=True), \
             patch.object(sys.stdout, "isatty", return_value=False), \
             patch("builtins.input", side_effect=KeyboardInterrupt) as mock_input, \
             patch("kinetic_devops.auth.getpass.getpass", side_effect=KeyboardInterrupt) as mock_getpass:
            with self.assertRaises(KeyboardInterrupt):   # reached the prompt (the guard didn't raise RuntimeError)
                mgr._fetch_token_kinetic(self._ctx())
        self.assertTrue(mock_getpass.called or mock_input.called)

if __name__ == "__main__":
    unittest.main()
