#!/usr/bin/env python3
import json
import os
import re
import runpy
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch, call

from acli import (
    CONTAINER_PROXY_CONFIG,
    CONTAINER_PROXY_SCRIPT,
    CONTAINER_PROXY_SOCKET,
    HostProxyBridge,
    build_pi_models_json,
    compute_no_proxy,
    copy_with_cow_rsync_fallback,
    get_ignored_paths,
    has_conflicting_network_opt,
    main,
    parse_pi_llama_url,
    parse_proxy_url,
)
from tinyproxy import (
    CONTAINER_TINYPROXY_CONF,
    CONTAINER_TINYPROXY_FILTER,
    TINYPROXY_IMAGE,
    TINYPROXY_PRESETS,
    TinyproxyServer,
    build_tinyproxy_conf,
    ensure_tinyproxy_image,
    merge_tinyproxy_host_port,
    parse_tinyproxy_spec,
)


class TestCopyWithCowRsyncFallback(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.p_path = Path(self.test_dir)

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    @patch("acli.subprocess.run")
    def test_reflink_success(self, mock_run):
        mock_run.return_value.returncode = 0
        src = self.p_path / "src.txt"
        dst = self.p_path / "dst.txt"
        src.touch()
        copy_with_cow_rsync_fallback(src, dst)
        mock_run.assert_called_once_with(
            ["cp", "--reflink=always", "-a", str(src), str(dst)],
            capture_output=True,
            text=True,
        )

    @patch("acli.subprocess.run")
    def test_reflink_fails_rsync_success_file(self, mock_run):
        mock_run.side_effect = [
            MagicMock(returncode=1),
            MagicMock(returncode=0),
        ]
        src = self.p_path / "src.txt"
        dst = self.p_path / "dst.txt"
        src.touch()
        copy_with_cow_rsync_fallback(src, dst)
        self.assertEqual(mock_run.call_count, 2)

    @patch("acli.subprocess.run")
    def test_reflink_fails_rsync_success_dir(self, mock_run):
        mock_run.side_effect = [
            MagicMock(returncode=1),
            MagicMock(returncode=0),
        ]
        src = self.p_path / "src_dir"
        dst = self.p_path / "dst_dir"
        src.mkdir()
        copy_with_cow_rsync_fallback(src, dst)
        self.assertEqual(mock_run.call_count, 2)

    @patch("acli.subprocess.run")
    def test_reflink_exception_rsync_exception_fallback_new_file(self, mock_run):
        mock_run.side_effect = Exception("Command failed")
        src = self.p_path / "src.txt"
        dst = self.p_path / "dst.txt"
        src.write_text("hello")
        copy_with_cow_rsync_fallback(src, dst)
        self.assertTrue(dst.exists())
        self.assertEqual(dst.read_text(), "hello")

    @patch("acli.subprocess.run")
    def test_reflink_fails_rsync_fails_fallback_new_dir(self, mock_run):
        mock_run.side_effect = [
            MagicMock(returncode=1),
            MagicMock(returncode=1),
        ]
        src = self.p_path / "src_dir"
        dst = self.p_path / "dst_dir"
        src.mkdir()
        (src / "sub.txt").write_text("content")
        copy_with_cow_rsync_fallback(src, dst)
        self.assertTrue((dst / "sub.txt").exists())

    @patch("acli.subprocess.run")
    def test_reflink_fails_rsync_fails_fallback_copytree(self, mock_run):
        src = self.p_path / "src_dir"
        dst = self.p_path / "dst_dir"
        src.mkdir()
        (src / "sub.txt").write_text("content")

        def side_effect(*args, **kwargs):
            if dst.exists():
                shutil.rmtree(dst)
            return MagicMock(returncode=1)

        mock_run.side_effect = side_effect
        copy_with_cow_rsync_fallback(src, dst)
        self.assertTrue((dst / "sub.txt").exists())

    @patch("acli.subprocess.run")
    def test_reflink_fails_rsync_fails_fallback_existing_dir(self, mock_run):
        mock_run.side_effect = [
            MagicMock(returncode=1),
            MagicMock(returncode=1),
        ]
        src = self.p_path / "src_dir"
        dst = self.p_path / "dst_dir"
        src.mkdir()
        dst.mkdir()

        f_new = src / "new.txt"
        f_new.write_text("new")
        
        f_newer = src / "newer.txt"
        f_newer.write_text("newer_src")
        
        f_older = src / "older.txt"
        f_older.write_text("older_src")

        d_newer = dst / "newer.txt"
        d_newer.write_text("newer_dst")

        d_older = dst / "older.txt"
        d_older.write_text("older_dst")

        os.utime(f_newer, (2000, 2000))
        os.utime(d_newer, (1000, 1000))

        os.utime(f_older, (1000, 1000))
        os.utime(d_older, (2000, 2000))

        copy_with_cow_rsync_fallback(src, dst)

        self.assertEqual((dst / "new.txt").read_text(), "new")
        self.assertEqual((dst / "newer.txt").read_text(), "newer_src")
        self.assertEqual((dst / "older.txt").read_text(), "older_dst")

    @patch("acli.subprocess.run")
    def test_reflink_fails_rsync_fails_fallback_existing_file(self, mock_run):
        mock_run.side_effect = [
            MagicMock(returncode=1),
            MagicMock(returncode=1),
        ]
        src1 = self.p_path / "src1.txt"
        dst1 = self.p_path / "dst1.txt"
        src1.write_text("src1_new")
        dst1.write_text("dst1_old")
        os.utime(src1, (2000, 2000))
        os.utime(dst1, (1000, 1000))

        copy_with_cow_rsync_fallback(src1, dst1)
        self.assertEqual(dst1.read_text(), "src1_new")

        src2 = self.p_path / "src2.txt"
        dst2 = self.p_path / "dst2.txt"
        src2.write_text("src2_old")
        dst2.write_text("dst2_new")
        os.utime(src2, (1000, 1000))
        os.utime(dst2, (2000, 2000))

        copy_with_cow_rsync_fallback(src2, dst2)
        self.assertEqual(dst2.read_text(), "dst2_new")


class TestGetIgnoredPaths(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.p_path = Path(self.test_dir)

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_no_gitignore(self):
        (self.p_path / "hello.py").touch()
        ignored = get_ignored_paths(self.p_path)
        self.assertEqual(ignored, [])

    @patch("acli.subprocess.run")
    def test_git_ls_files_success(self, mock_run):
        (self.p_path / ".gitignore").write_text("*.log\n")
        (self.p_path / "app.log").touch()
        (self.p_path / "build").mkdir()
        (self.p_path / "build" / "out.o").touch()

        mock_run.return_value = MagicMock(
            returncode=0,
            stdout="app.log\nbuild/\nbuild/out.o\n\n"
        )
        ignored = get_ignored_paths(self.p_path)
        rel_strings = [str(p) for p in ignored]
        self.assertIn("app.log", rel_strings)
        self.assertIn("build", rel_strings)
        # Parent pruning test (lines 699-700)
        self.assertNotIn("build/out.o", rel_strings)

    @patch("acli.subprocess.run")
    def test_git_ls_files_exception_fallback(self, mock_run):
        mock_run.side_effect = Exception("git error")
        (self.p_path / ".gitignore").write_text("*.log\n")
        (self.p_path / "app.log").touch()

        ignored = get_ignored_paths(self.p_path)
        rel_strings = [str(p) for p in ignored]
        self.assertIn("app.log", rel_strings)

    @patch("acli.subprocess.run")
    def test_git_ls_files_nonzero_fallback(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stdout="")
        (self.p_path / ".gitignore").write_text("*.log\n")
        (self.p_path / "app.log").touch()

        ignored = get_ignored_paths(self.p_path)
        rel_strings = [str(p) for p in ignored]
        self.assertIn("app.log", rel_strings)

    @patch("acli.subprocess.run")
    def test_gitignore_read_text_exception(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stdout="")
        gi_file = self.p_path / ".gitignore"
        gi_file.touch()

        with patch.object(Path, "read_text", side_effect=Exception("Read error")):
            ignored = get_ignored_paths(self.p_path)
            self.assertEqual(ignored, [])

    @patch("acli.subprocess.run")
    def test_gitignore_empty_and_comments(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stdout="")
        (self.p_path / ".gitignore").write_text("# Only a comment\n\n   \n")
        (self.p_path / "file.txt").touch()

        ignored = get_ignored_paths(self.p_path)
        self.assertEqual(ignored, [])

    @patch("acli.subprocess.run")
    def test_gitignore_pattern_matching(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stdout="")
        gitignore_content = """
# Comments
build/
*.log
!important.log
dir/sub/
/root_only.txt
"""
        (self.p_path / ".gitignore").write_text(gitignore_content)
        (self.p_path / "build").mkdir()
        (self.p_path / "build" / "out.o").touch()
        (self.p_path / "test.log").touch()
        (self.p_path / "important.log").touch()

        dot_git = self.p_path / ".git"
        dot_git.mkdir()
        (dot_git / "HEAD").touch()
        
        dir_sub = self.p_path / "dir" / "sub"
        dir_sub.mkdir(parents=True)
        (dir_sub / "data.txt").touch()

        (self.p_path / "root_only.txt").touch()

        ignored = get_ignored_paths(self.p_path)
        rel_strings = [str(p) for p in ignored]

        self.assertIn("build", rel_strings)
        self.assertIn("test.log", rel_strings)
        self.assertNotIn("important.log", rel_strings)
        self.assertIn("dir/sub", rel_strings)
        self.assertIn("root_only.txt", rel_strings)
        self.assertNotIn("build/out.o", rel_strings)

    @patch("acli.subprocess.run")
    def test_gitignore_relative_to_value_error(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stdout="")
        (self.p_path / ".gitignore").write_text("*.txt\n")

        fail_file = self.p_path / "fail_rel.txt"
        fail_file.touch()

        orig_rel = Path.relative_to
        def mock_rel(self_obj, other):
            if "fail_rel" in str(self_obj):
                raise ValueError("Relative to error")
            return orig_rel(self_obj, other)

        with patch.object(Path, "relative_to", autospec=True, side_effect=mock_rel):
            ignored = get_ignored_paths(self.p_path)
            rel_strings = [str(p) for p in ignored]
            self.assertNotIn("fail_rel.txt", rel_strings)

    @patch("acli.subprocess.run")
    def test_git_folder_and_nonexistent_paths_pruned(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=0,
            stdout=".git/config\ngit_dir/file\nnonexistent.txt\nvalid.txt\n"
        )
        (self.p_path / ".gitignore").write_text("dummy\n")
        (self.p_path / "valid.txt").touch()

        ignored = get_ignored_paths(self.p_path)
        rel_strings = [str(p) for p in ignored]
        self.assertEqual(rel_strings, ["valid.txt"])


class TestMainFunction(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.p_path = Path(self.test_dir)
        self.userns_patcher = patch("acli.check_userns_supported", return_value=True)
        self.mock_userns_supported = self.userns_patcher.start()

    def tearDown(self):
        self.userns_patcher.stop()
        for root, dirs, files in os.walk(self.test_dir):
            for d in dirs:
                os.chmod(os.path.join(root, d), 0o777)
            for f in files:
                os.chmod(os.path.join(root, f), 0o666)
        shutil.rmtree(self.test_dir, ignore_errors=True)

    @patch("acli.subprocess.run")
    def test_codex_credentials_survive_relaunch(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout="REPOSITORY TAG IMAGE ID CREATED SIZE\nagcli-base latest test\n",
            returncode=0,
        )
        fake_home = self.p_path / "home"
        codex_dir = fake_home / ".codex"
        codex_dir.mkdir(parents=True)
        (codex_dir / "auth.json").write_text("host-credential")
        slug = str(self.p_path.resolve()).replace("/", "_").lstrip("_")
        storage = fake_home / ".acli" / "projects" / slug / "codex" / "config"

        def seed(src, dst):
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src, dst)

        with patch("pathlib.Path.home", return_value=fake_home), patch(
            "sys.argv", ["acli", str(self.p_path), "--tools", "codex",
                         "--persistence", "per-project", "--tools-ro"]
        ), patch("sys.exit"), patch(
            "acli.copy_with_cow_rsync_fallback", side_effect=seed
        ) as copy:
            main()
            self.assertEqual((storage / "auth.json").read_text(), "host-credential")
            (storage / "auth.json").write_text("refreshed-container-credential")
            main()
            self.assertEqual((storage / "auth.json").read_text(),
                             "refreshed-container-credential")
            copy.assert_called_once_with(codex_dir, storage)
            run_cmd = mock_run.call_args.args[0]
            self.assertIn(f"{storage}:{codex_dir}", run_cmd)

    @patch("acli.subprocess.run")
    def test_antigravity_settings_and_credentials_survive_relaunch(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout="REPOSITORY TAG IMAGE ID CREATED SIZE\nagcli-base latest test\n",
            returncode=0,
        )
        fake_home = self.p_path / "home"
        ag_dir = fake_home / ".gemini" / "antigravity-cli"
        ag_dir.mkdir(parents=True)
        (ag_dir / "settings.json").write_text("host-credential")
        slug = str(self.p_path.resolve()).replace("/", "_").lstrip("_")
        storage = fake_home / ".acli" / "projects" / slug / "antigravity-cli" / "config"

        def seed(src, dst):
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src, dst)

        with patch("pathlib.Path.home", return_value=fake_home), patch(
            "sys.argv", ["acli", str(self.p_path), "--tools", "antigravity",
                         "--persistence", "per-project", "--tools-ro"]
        ), patch("sys.exit"), patch(
            "acli.copy_with_cow_rsync_fallback", side_effect=seed
        ) as copy:
            main()
            self.assertEqual((storage / "settings.json").read_text(), "host-credential")
            (storage / "settings.json").write_text("refreshed-container-credential")
            main()
            self.assertEqual((storage / "settings.json").read_text(),
                             "refreshed-container-credential")
            copy.assert_called_once_with(ag_dir, storage)
            run_cmd = mock_run.call_args.args[0]
            self.assertIn(f"{storage}:{ag_dir}", run_cmd)

    @patch("acli.subprocess.run")
    def test_codex_mount_without_existing_host_configuration(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout="REPOSITORY TAG IMAGE ID CREATED SIZE\nagcli-base latest test\n",
            returncode=0,
        )
        fake_home = self.p_path / "home"
        with patch("pathlib.Path.home", return_value=fake_home), patch(
            "sys.argv", ["acli", str(self.p_path), "--tools", "codex",
                         "--persistence", "global"]
        ), patch("sys.exit"):
            main()
        codex_dir = fake_home / ".codex"
        self.assertTrue(codex_dir.is_dir())
        self.assertEqual(codex_dir.stat().st_mode & 0o777, 0o700)
        self.assertIn(f"{codex_dir}:{codex_dir}", mock_run.call_args.args[0])

    @patch("acli.subprocess.run")
    def test_cline_credentials_survive_relaunch(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout="REPOSITORY TAG IMAGE ID CREATED SIZE\nagcli-base latest test\n",
            returncode=0,
        )
        fake_home = self.p_path / "home"
        cline_dir = fake_home / ".cline"
        cline_data = cline_dir / "data"
        cline_data.mkdir(parents=True)
        (cline_data / "secrets.json").write_text('{"token": "host-credential"}')
        (cline_data / "globalState.json").write_text('{"provider": "anthropic"}')
        slug = str(self.p_path.resolve()).replace("/", "_").lstrip("_")
        storage = fake_home / ".acli" / "projects" / slug / "cline" / "config"

        def seed(src, dst):
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src, dst)

        with patch("pathlib.Path.home", return_value=fake_home), patch(
            "sys.argv", ["acli", str(self.p_path), "--tools", "cline",
                         "--persistence", "per-project", "--tools-ro"]
        ), patch("sys.exit"), patch(
            "acli.copy_with_cow_rsync_fallback", side_effect=seed
        ) as copy:
            main()
            self.assertEqual((storage / "data" / "secrets.json").read_text(),
                             '{"token": "host-credential"}')
            (storage / "data" / "secrets.json").write_text(
                '{"token": "refreshed-container-credential"}'
            )
            main()
            self.assertEqual((storage / "data" / "secrets.json").read_text(),
                             '{"token": "refreshed-container-credential"}')
            copy.assert_called_once_with(cline_dir, storage)
            run_cmd = mock_run.call_args.args[0]
            self.assertIn(f"{storage}:{cline_dir}", run_cmd)

    @patch("acli.subprocess.run")
    def test_cline_mount_without_existing_host_configuration(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout="REPOSITORY TAG IMAGE ID CREATED SIZE\nagcli-base latest test\n",
            returncode=0,
        )
        fake_home = self.p_path / "home"
        with patch("pathlib.Path.home", return_value=fake_home), patch(
            "sys.argv", ["acli", str(self.p_path), "--tools", "cline",
                         "--persistence", "global"]
        ), patch("sys.exit"):
            main()
        cline_dir = fake_home / ".cline"
        self.assertTrue(cline_dir.is_dir())
        self.assertEqual(cline_dir.stat().st_mode & 0o777, 0o700)
        self.assertIn(f"{cline_dir}:{cline_dir}", mock_run.call_args.args[0])

    @patch("acli.subprocess.run")
    def test_pi_credentials_survive_relaunch(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout="REPOSITORY TAG IMAGE ID CREATED SIZE\nagcli-base latest test\n",
            returncode=0,
        )
        fake_home = self.p_path / "home"
        pi_dir = fake_home / ".pi"
        pi_agent = pi_dir / "agent"
        pi_agent.mkdir(parents=True)
        (pi_agent / "auth.json").write_text('{"token": "host-credential"}')
        (pi_agent / "models.json").write_text('{"providers": ["llama.cpp"]}')
        (pi_agent / "settings.json").write_text('{"defaultProvider": "llama.cpp"}')
        slug = str(self.p_path.resolve()).replace("/", "_").lstrip("_")
        storage = fake_home / ".acli" / "projects" / slug / "pi" / "config"

        def seed(src, dst):
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src, dst)

        env_vars = {
            "LLAMA_BASE_URL": "http://llama.remote.server:8080",
            "LLAMA_SERVER_URL": "http://llama.remote.server:8080/v1",
            "LLAMA_API_KEY": "secret-key",
            "HF_TOKEN": "hf_test_token",
        }

        with patch("pathlib.Path.home", return_value=fake_home), patch(
            "sys.argv", ["acli", str(self.p_path), "--tools", "pi",
                         "--persistence", "per-project", "--tools-ro"]
        ), patch.dict(os.environ, env_vars), patch("sys.exit"), patch(
            "acli.copy_with_cow_rsync_fallback", side_effect=seed
        ) as copy:
            main()
            self.assertEqual((storage / "agent" / "auth.json").read_text(),
                             '{"token": "host-credential"}')
            (storage / "agent" / "auth.json").write_text(
                '{"token": "refreshed-container-credential"}'
            )
            main()
            self.assertEqual((storage / "agent" / "auth.json").read_text(),
                             '{"token": "refreshed-container-credential"}')
            copy.assert_called_once_with(pi_dir, storage)
            run_cmd = mock_run.call_args.args[0]
            self.assertIn(f"{storage}:{pi_dir}", run_cmd)
            self.assertIn("-e", run_cmd)
            self.assertIn("LLAMA_BASE_URL=http://llama.remote.server:8080", run_cmd)
            self.assertIn("LLAMA_SERVER_URL=http://llama.remote.server:8080/v1", run_cmd)
            self.assertIn("LLAMA_API_KEY=secret-key", run_cmd)
            self.assertIn("HF_TOKEN=hf_test_token", run_cmd)

    @patch("acli.subprocess.run")
    def test_pi_mount_without_existing_host_configuration(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout="REPOSITORY TAG IMAGE ID CREATED SIZE\nagcli-base latest test\n",
            returncode=0,
        )
        fake_home = self.p_path / "home"
        with patch("pathlib.Path.home", return_value=fake_home), patch(
            "sys.argv", ["acli", str(self.p_path), "--tools", "pi",
                         "--persistence", "global"]
        ), patch("sys.exit"):
            main()
        pi_dir = fake_home / ".pi"
        self.assertTrue(pi_dir.is_dir())
        self.assertEqual(pi_dir.stat().st_mode & 0o777, 0o700)
        self.assertIn(f"{pi_dir}:{pi_dir}", mock_run.call_args.args[0])

    def test_main_nonexistent_project_dir(self):
        non_existent = str(self.p_path / "no_dir")
        with patch("sys.argv", ["acli", non_existent]):
            with self.assertRaises(SystemExit) as cm:
                main()
            self.assertEqual(cm.exception.code, 1)

    @patch("acli.subprocess.run")
    @patch("acli.subprocess.Popen")
    def test_main_agcli_base_missing_creation_failure(self, mock_popen, mock_run):
        mock_run.side_effect = [
            MagicMock(stdout="REPOSITORY TAG IMAGE ID CREATED SIZE\n"),
            MagicMock(returncode=0),
            MagicMock(returncode=0),
        ]
        proc_mock = MagicMock()
        proc_mock.communicate.return_value = (b"", b"")
        proc_mock.returncode = 2
        mock_popen.return_value = proc_mock

        with patch("sys.argv", ["acli", str(self.p_path)]):
            with self.assertRaises(SystemExit) as cm:
                main()
            self.assertEqual(cm.exception.code, 2)

    @patch("acli.subprocess.run")
    @patch("acli.subprocess.Popen")
    def test_main_agcli_base_missing_creation_success(self, mock_popen, mock_run):
        mock_run.side_effect = [
            MagicMock(stdout="REPOSITORY TAG IMAGE ID CREATED SIZE\n"),
            MagicMock(returncode=0),
            MagicMock(returncode=0),
            MagicMock(returncode=0),
            MagicMock(returncode=0),
            MagicMock(returncode=0),
        ]
        proc_mock = MagicMock()
        proc_mock.communicate.return_value = (b"", b"")
        proc_mock.returncode = 0
        mock_popen.return_value = proc_mock

        fake_home = self.p_path / "fake_home"
        fake_home.mkdir()

        with patch("pathlib.Path.home", return_value=fake_home):
            with patch("sys.argv", ["acli", str(self.p_path), "--tools", "copilot"]):
                with patch("sys.exit") as mock_exit:
                    main()
                    mock_exit.assert_called_once_with(0)

    @patch("acli.subprocess.run")
    def test_main_full_options_and_tool_mounts(self, mock_run):
        def subprocess_run_side_effect(cmd, *args, **kwargs):
            if "podman" in cmd and "images" in cmd:
                return MagicMock(stdout="REPOSITORY TAG IMAGE ID CREATED SIZE\nagcli-base latest 12345 2 hours ago 1GB\n", returncode=0)
            elif "git" in cmd and "ls-files" in cmd:
                return MagicMock(stdout="ignored.txt\n", returncode=0)
            return MagicMock(stdout="", returncode=0)

        mock_run.side_effect = subprocess_run_side_effect

        fake_home = self.p_path / "fake_home"
        copilot_dir = fake_home / ".copilot"
        vibe_dir = fake_home / ".vibe"
        ag_dir = fake_home / ".gemini" / "antigravity-cli"

        copilot_dir.mkdir(parents=True)
        vibe_dir.mkdir(parents=True)
        ag_dir.mkdir(parents=True)

        (copilot_dir / "command-history-state.json").write_text("{}")
        (copilot_dir / "session-store.db").touch()
        (vibe_dir / "vibehistory").write_text("hist")
        (ag_dir / "history.jsonl").write_text("{}")
        (ag_dir / "conversation_summaries.db").touch()

        symlink_file = ag_dir / "cli.log"
        target_log = ag_dir / "cli_target.log"
        target_log.touch()
        symlink_file.symlink_to(target_log)

        claude_dir = fake_home / ".claude"
        claude_dir.mkdir(parents=True)
        (claude_dir / "history.jsonl").write_text("{}")
        (claude_dir / "settings.json").write_text("{}")
        (claude_dir / ".credentials.json").write_text('{"token": "test"}')
        claude_json = fake_home / ".claude.json"
        claude_json.write_text('{"oauth": "token"}')

        codex_dir = fake_home / ".codex"
        codex_dir.mkdir(parents=True)
        (codex_dir / "config.toml").write_text('model = "o3"\n')
        (codex_dir / "instructions.md").write_text("# Instructions\n")
        (codex_dir / "auth.json").write_text('{"token": "test"}')
        (codex_dir / "history.jsonl").write_text('{"session": "test"}\n')

        cline_dir = fake_home / ".cline"
        cline_dir.mkdir(parents=True)
        (cline_dir / "data").mkdir(parents=True)
        (cline_dir / "data" / "secrets.json").write_text('{"token": "test"}')
        (cline_dir / "data" / "globalState.json").write_text('{"provider": "anthropic"}')

        pi_dir = fake_home / ".pi"
        pi_dir.mkdir(parents=True)
        (pi_dir / "agent").mkdir(parents=True)
        (pi_dir / "agent" / "auth.json").write_text('{"token": "test"}')
        (pi_dir / "agent" / "models.json").write_text('{"providers": ["llama.cpp"]}')

        (self.p_path / ".gitignore").write_text("ignored.txt\n")
        (self.p_path / "ignored.txt").touch()

        root_git = self.p_path / ".git"
        root_git.mkdir()
        (root_git / "hooks").mkdir()
        (root_git / "config").touch()

        sub_git_dir = self.p_path / "sub_repo" / ".git"
        sub_git_dir.mkdir(parents=True)
        (sub_git_dir / "hooks").mkdir()

        sub_git_file = self.p_path / "sub_worktree" / ".git"
        sub_git_file.parent.mkdir(parents=True)
        gitdir_target = self.p_path / "gitdir_target"
        gitdir_target.mkdir()
        (gitdir_target / "hooks").mkdir()
        (gitdir_target / "config").touch()
        sub_git_file.write_text(f"gitdir: {gitdir_target}")

        rel_gitdir_file = self.p_path / "rel_worktree" / ".git"
        rel_gitdir_file.parent.mkdir(parents=True)
        rel_target = self.p_path / "rel_worktree" / "gitdir_rel"
        rel_target.mkdir()
        (rel_target / "config").touch()
        rel_gitdir_file.write_text("gitdir: gitdir_rel")

        invalid_gitdir_file = self.p_path / "invalid_worktree" / ".git"
        invalid_gitdir_file.parent.mkdir(parents=True)
        invalid_gitdir_file.write_text("gitdir: /nonexistent/path")

        bad_gitdir_file = self.p_path / "bad_worktree" / ".git"
        bad_gitdir_file.parent.mkdir(parents=True)
        bad_gitdir_file.write_text("gitdir: something")
        os.chmod(bad_gitdir_file, 0o000)

        # User git configs
        (fake_home / ".gitconfig").touch()
        git_cfg_dir = fake_home / ".config" / "git"
        git_cfg_dir.mkdir(parents=True)
        (git_cfg_dir / "config").touch()

        # Workspace protection targets
        (self.p_path / ".envrc").touch()
        vscode_dir = self.p_path / ".vscode"
        vscode_dir.mkdir()
        (vscode_dir / "tasks.json").touch()
        (vscode_dir / "launch.json").touch()
        (vscode_dir / "settings.json").touch()
        (self.p_path / ".idea").mkdir()

        # Mask env targets
        (self.p_path / ".env").touch()
        (self.p_path / ".env.local").touch()
        (self.p_path / ".env.acli").touch()

        # Pre-create per-project claude storage so the "already exists" branches are covered
        project_slug = str(self.p_path.resolve()).replace("/", "_").lstrip("_")
        claude_proj_storage = fake_home / ".acli" / "projects" / project_slug / "claude"
        claude_proj_config = claude_proj_storage / "config"
        claude_proj_config.mkdir(parents=True, exist_ok=True)
        (claude_proj_config / "settings.json").write_text("{}")
        (claude_proj_storage / ".claude.json").write_text('{"oauth": "cached"}')

        codex_proj_storage = fake_home / ".acli" / "projects" / project_slug / "codex"
        codex_proj_config = codex_proj_storage / "config"
        codex_proj_config.mkdir(parents=True, exist_ok=True)
        (codex_proj_config / "config.toml").write_text('model = "o3"\n')

        cline_proj_storage = fake_home / ".acli" / "projects" / project_slug / "cline"
        cline_proj_config = cline_proj_storage / "config"
        cline_proj_config.mkdir(parents=True, exist_ok=True)
        (cline_proj_config / "data").mkdir(parents=True, exist_ok=True)
        (cline_proj_config / "data" / "secrets.json").write_text('{"token": "test"}')

        pi_proj_storage = fake_home / ".acli" / "projects" / project_slug / "pi"
        pi_proj_config = pi_proj_storage / "config"
        pi_proj_config.mkdir(parents=True, exist_ok=True)
        (pi_proj_config / "agent").mkdir(parents=True, exist_ok=True)
        (pi_proj_config / "agent" / "auth.json").write_text('{"token": "test"}')

        # Test case 1: git-mode=ro, git-hooks-mode=tmpfs, persistence=per-project, tools-ro=true
        with patch("pathlib.Path.home", return_value=fake_home):
            with patch("sys.argv", [
                "acli", str(self.p_path),
                "--git-mode", "ro",
                "--git-hooks-mode", "tmpfs",
                "--gitignore-mode", "mask",
                "--persistence", "per-project",
                "--tools-ro",
                "--workspace-protection",
                "--mask-env",
                "--memory", "8G",
            ]):
                with patch("sys.exit") as mock_exit:
                    main()
                    mock_exit.assert_called_once_with(0)

        # Test case 2: git-mode=rw, git-hooks-mode=ro, persistence=global, tools-ro=true
        with patch("pathlib.Path.home", return_value=fake_home):
            with patch("sys.argv", [
                "acli", str(self.p_path),
                "--git-mode", "rw",
                "--git-hooks-mode", "ro",
                "--gitignore-mode", "ro",
                "--persistence", "global",
                "--tools-ro",
                "--no-workspace-protection",
                "--no-mask-env",
            ]):
                with patch("sys.exit") as mock_exit:
                    main()
                    mock_exit.assert_called_once_with(0)

        # Test case 3: git-mode=rw, git-hooks-mode=tmpfs, gitignore-mode=rw, tools-ro=false
        with patch("pathlib.Path.home", return_value=fake_home):
            with patch("sys.argv", [
                "acli", str(self.p_path),
                "--git-mode", "rw",
                "--git-hooks-mode", "tmpfs",
                "--gitignore-mode", "rw",
                "--no-tools-ro",
            ]):
                with patch("sys.exit") as mock_exit:
                    main()
                    mock_exit.assert_called_once_with(0)

    @patch("acli.subprocess.run")
    def test_main_env_var_defaults_and_write_bytes_exception(self, mock_run):
        mock_run.return_value = MagicMock(stdout="agcli-base latest\nheader line\n", returncode=0)

        fake_home = self.p_path / "fake_home"
        copilot_dir = fake_home / ".copilot"
        vibe_dir = fake_home / ".vibe"
        ag_dir = fake_home / ".gemini" / "antigravity-cli"
        copilot_dir.mkdir(parents=True)
        vibe_dir.mkdir(parents=True)
        ag_dir.mkdir(parents=True)

        (copilot_dir / "command-history-state.json").write_text("{}")
        (copilot_dir / "session-store.db").touch()
        (vibe_dir / "vibehistory").write_text("hist")
        (ag_dir / "history.jsonl").write_text("{}")
        (ag_dir / "conversation_summaries.db").touch()

        claude_dir = fake_home / ".claude"
        claude_dir.mkdir(parents=True)
        (claude_dir / "history.jsonl").write_text("{}")
        claude_json = fake_home / ".claude.json"
        claude_json.write_text('{"oauth": "token"}')

        codex_dir = fake_home / ".codex"
        codex_dir.mkdir(parents=True)
        (codex_dir / "config.toml").write_text('model = "o3"\n')

        cline_dir = fake_home / ".cline"
        cline_dir.mkdir(parents=True)
        (cline_dir / "data").mkdir(parents=True)
        (cline_dir / "data" / "globalState.json").write_text("{}")

        pi_dir = fake_home / ".pi"
        pi_dir.mkdir(parents=True)
        (pi_dir / "agent").mkdir(parents=True)
        (pi_dir / "agent" / "auth.json").write_text('{"token": "test"}')

        env_override = {
            "ACLI_MEMORY": "32G",
            "ACLI_TOOLS": "copilot,vibe,antigravity,claude,codex,cline,pi",
            "ACLI_PERSISTENCE": "invalid_persistence_value",
            "ACLI_TOOLS_RO": "1",
            "ACLI_GIT_MODE": "",
            "ACLI_GIT_PROTECTION": "false",
            "ACLI_GIT_HOOKS_MODE": "",
            "ACLI_GITIGNORE_MODE": "invalid_mode",
            "ACLI_WORKSPACE_PROTECTION": "off",
            "ACLI_MASK_ENV": "0",
        }

        original_write_bytes = Path.write_bytes
        def mock_write_bytes(path_obj, data):
            if "proj_storage_root" in str(path_obj) or ".acli" in str(path_obj):
                raise PermissionError("Permission denied")
            return original_write_bytes(path_obj, data)

        with patch("pathlib.Path.home", return_value=fake_home):
            with patch.dict(os.environ, env_override):
                with patch("sys.argv", ["acli", str(self.p_path)]):
                    with patch.object(Path, "write_bytes", side_effect=mock_write_bytes):
                        with patch("sys.exit") as mock_exit:
                            main()
                            mock_exit.assert_called_once_with(0)

    @patch("acli.subprocess.run")
    def test_main_git_protection_env_modes(self, mock_run):
        mock_run.return_value = MagicMock(stdout="agcli-base latest\nheader line\n", returncode=0)

        fake_home = self.p_path / "fake_home"
        fake_home.mkdir()

        env_override = {
            "ACLI_GIT_MODE": "",
            "ACLI_GIT_PROTECTION": "tmpfs",
            "ACLI_GIT_HOOKS_MODE": "",
        }
        with patch("pathlib.Path.home", return_value=fake_home):
            with patch.dict(os.environ, env_override):
                with patch("sys.argv", ["acli", str(self.p_path)]):
                    with patch("sys.exit") as mock_exit:
                        main()
                        mock_exit.assert_called_once_with(0)

        env_override_ro = {
            "ACLI_GIT_MODE": "",
            "ACLI_GIT_PROTECTION": "true",
            "ACLI_GIT_HOOKS_MODE": "",
        }
        with patch("pathlib.Path.home", return_value=fake_home):
            with patch.dict(os.environ, env_override_ro):
                with patch("sys.argv", ["acli", str(self.p_path)]):
                    with patch("sys.exit") as mock_exit:
                        main()
                        mock_exit.assert_called_once_with(0)

    @patch("acli.subprocess.run")
    def test_main_userns_behavior(self, mock_run):
        mock_run.return_value = MagicMock(stdout="agcli-base latest\nheader line\n", returncode=0)
        fake_home = self.p_path / "fake_home"
        fake_home.mkdir()

        # Helper to extract the podman run command from mock_run calls
        def get_podman_run_cmd():
            for call_args in mock_run.call_args_list:
                args_list = call_args[0][0]
                if len(args_list) >= 2 and args_list[0] == "podman" and args_list[1] == "run":
                    return args_list
            return None

        # Case 1: default 'auto' userns, with os.getuid returning 1000 (rootless) and check_userns_supported returning True
        mock_run.reset_mock()
        with patch("pathlib.Path.home", return_value=fake_home):
            with patch("os.getuid", return_value=1000):
                with patch("sys.argv", ["acli", str(self.p_path)]):
                    with patch("sys.exit") as mock_exit:
                        main()
                        mock_exit.assert_called_once_with(0)
        cmd = get_podman_run_cmd()
        self.assertIsNotNone(cmd)
        self.assertIn("--userns=keep-id:uid=0,gid=0", cmd)

        # Case 2: default 'auto' userns, but check_userns_supported returns False
        self.mock_userns_supported.return_value = False
        mock_run.reset_mock()
        with patch("pathlib.Path.home", return_value=fake_home):
            with patch("os.getuid", return_value=1000):
                with patch("sys.argv", ["acli", str(self.p_path)]):
                    with patch("sys.exit") as mock_exit:
                        main()
                        mock_exit.assert_called_once_with(0)
        cmd = get_podman_run_cmd()
        self.assertIsNotNone(cmd)
        userns_flags = [arg for arg in cmd if arg.startswith("--userns")]
        self.assertEqual(len(userns_flags), 0)

        # Restore userns patcher to return True
        self.mock_userns_supported.return_value = True

        # Case 3: --userns=none explicitly passed
        mock_run.reset_mock()
        with patch("pathlib.Path.home", return_value=fake_home):
            with patch("os.getuid", return_value=1000):
                with patch("sys.argv", ["acli", str(self.p_path), "--userns", "none"]):
                    with patch("sys.exit") as mock_exit:
                        main()
                        mock_exit.assert_called_once_with(0)
        cmd = get_podman_run_cmd()
        self.assertIsNotNone(cmd)
        userns_flags = [arg for arg in cmd if arg.startswith("--userns")]
        self.assertEqual(len(userns_flags), 0)

        # Case 4: --userns=keep-id explicitly passed
        mock_run.reset_mock()
        with patch("pathlib.Path.home", return_value=fake_home):
            with patch("os.getuid", return_value=1000):
                with patch("sys.argv", ["acli", str(self.p_path), "--userns", "keep-id"]):
                    with patch("sys.exit") as mock_exit:
                        main()
                        mock_exit.assert_called_once_with(0)
        cmd = get_podman_run_cmd()
        self.assertIsNotNone(cmd)
        self.assertIn("--userns=keep-id", cmd)

        # Case 5: ACLI_USERNS env var explicitly passed
        mock_run.reset_mock()
        with patch("pathlib.Path.home", return_value=fake_home):
            with patch("os.getuid", return_value=1000):
                with patch.dict(os.environ, {"ACLI_USERNS": "keep-id:uid=1000,gid=1000"}):
                    with patch("sys.argv", ["acli", str(self.p_path)]):
                        with patch("sys.exit") as mock_exit:
                            main()
                            mock_exit.assert_called_once_with(0)
        cmd = get_podman_run_cmd()
        self.assertIsNotNone(cmd)
        self.assertIn("--userns=keep-id:uid=1000,gid=1000", cmd)

    @patch("acli.subprocess.run")
    def test_main_container_opts_cli_and_env(self, mock_run):
        mock_run.return_value = MagicMock(stdout="agcli-base latest\nheader line\n", returncode=0)
        fake_home = self.p_path / "fake_home"
        fake_home.mkdir()

        def get_podman_run_cmd():
            for call_args in mock_run.call_args_list:
                args_list = call_args[0][0]
                if len(args_list) >= 2 and args_list[0] == "podman" and args_list[1] == "run":
                    return args_list
            return None

        # Case 1: value from environment variable
        mock_run.reset_mock()
        with patch("pathlib.Path.home", return_value=fake_home):
            with patch.dict(os.environ, {"ACLI_CONTAINER_OPTS": "--network host --ipc host"}):
                with patch("sys.argv", ["acli", str(self.p_path)]):
                    with patch("sys.exit") as mock_exit:
                        main()
                        mock_exit.assert_called_once_with(0)
        cmd = get_podman_run_cmd()
        self.assertIsNotNone(cmd)
        self.assertIn("--network", cmd)
        self.assertIn("host", cmd)
        self.assertIn("--ipc", cmd)

        # Case 2: CLI value overrides environment variable
        mock_run.reset_mock()
        with patch("pathlib.Path.home", return_value=fake_home):
            with patch.dict(os.environ, {"ACLI_CONTAINER_OPTS": "--network host"}):
                with patch("sys.argv", ["acli", str(self.p_path), "--container-opts", "--ipc host"]):
                    with patch("sys.exit") as mock_exit:
                        main()
                        mock_exit.assert_called_once_with(0)
        cmd = get_podman_run_cmd()
        self.assertIsNotNone(cmd)
        self.assertIn("--ipc", cmd)
        self.assertIn("host", cmd)
        self.assertNotIn("--network", cmd)

    @patch("acli.subprocess.run")
    def test_main_invalid_container_opts_exits(self, mock_run):
        mock_run.return_value = MagicMock(stdout="agcli-base latest\nheader line\n", returncode=0)
        with patch("sys.argv", ["acli", str(self.p_path), "--container-opts", "\""]):
            with self.assertRaises(SystemExit) as cm:
                main()
            self.assertEqual(cm.exception.code, 2)

    @patch("acli.subprocess.run")
    def test_gitignore_mode_tmpfs_file_and_directory(self, mock_run):
        def subprocess_run_side_effect(cmd, *args, **kwargs):
            if "podman" in cmd and "images" in cmd:
                return MagicMock(stdout="REPOSITORY TAG IMAGE ID CREATED SIZE\nagcli-base latest 12345 2 hours ago 1GB\n", returncode=0)
            elif "git" in cmd and "ls-files" in cmd:
                return MagicMock(stdout="ignored_file.txt\nignored_dir/\n", returncode=0)
            elif "cp" in cmd or "rsync" in cmd:
                return MagicMock(returncode=1)
            return MagicMock(stdout="", returncode=0)

        mock_run.side_effect = subprocess_run_side_effect

        fake_home = self.p_path / "fake_home"
        fake_home.mkdir()

        (self.p_path / ".gitignore").write_text("ignored_file.txt\nignored_dir/\n")
        ignored_file = self.p_path / "ignored_file.txt"
        ignored_file.write_text("secret file content")
        ignored_dir = self.p_path / "ignored_dir"
        ignored_dir.mkdir()
        (ignored_dir / "child.txt").write_text("child content")

        with patch("pathlib.Path.home", return_value=fake_home), patch(
            "sys.argv", ["acli", str(self.p_path), "--gitignore-mode", "tmpfs"]
        ), patch("sys.exit"):
            main()

        cmd = mock_run.call_args.args[0]
        self.assertIn("--tmpfs", cmd)
        self.assertIn(str(ignored_dir), cmd)
        self.assertIn(f"/dev/null:{ignored_file}", cmd)

    @patch("acli.subprocess.run")
    def test_gitignore_mode_default_is_tmpfs(self, mock_run):
        def subprocess_run_side_effect(cmd, *args, **kwargs):
            if "podman" in cmd and "images" in cmd:
                return MagicMock(stdout="REPOSITORY TAG IMAGE ID CREATED SIZE\nagcli-base latest 12345 2 hours ago 1GB\n", returncode=0)
            elif "git" in cmd and "ls-files" in cmd:
                return MagicMock(stdout="ignored_file.txt\nignored_dir/\n", returncode=0)
            elif "cp" in cmd or "rsync" in cmd:
                return MagicMock(returncode=1)
            return MagicMock(stdout="", returncode=0)

        mock_run.side_effect = subprocess_run_side_effect

        fake_home = self.p_path / "fake_home"
        fake_home.mkdir()

        (self.p_path / ".gitignore").write_text("ignored_file.txt\nignored_dir/\n")
        ignored_file = self.p_path / "ignored_file.txt"
        ignored_file.touch()
        ignored_dir = self.p_path / "ignored_dir"
        ignored_dir.mkdir()

        with patch("pathlib.Path.home", return_value=fake_home), patch(
            "sys.argv", ["acli", str(self.p_path)]
        ), patch("sys.exit"):
            main()

        cmd = mock_run.call_args.args[0]
        self.assertIn("--tmpfs", cmd)
        self.assertIn(str(ignored_dir), cmd)
        self.assertIn(f"/dev/null:{ignored_file}", cmd)

    @patch("acli.subprocess.run")
    def test_gitignore_mode_mask(self, mock_run):
        def subprocess_run_side_effect(cmd, *args, **kwargs):
            if "podman" in cmd and "images" in cmd:
                return MagicMock(stdout="REPOSITORY TAG IMAGE ID CREATED SIZE\nagcli-base latest 12345 2 hours ago 1GB\n", returncode=0)
            elif "git" in cmd and "ls-files" in cmd:
                return MagicMock(stdout="ignored_file.txt\nignored_dir/\n", returncode=0)
            elif "cp" in cmd or "rsync" in cmd:
                return MagicMock(returncode=1)
            return MagicMock(stdout="", returncode=0)

        mock_run.side_effect = subprocess_run_side_effect

        fake_home = self.p_path / "fake_home"
        fake_home.mkdir()

        (self.p_path / ".gitignore").write_text("ignored_file.txt\nignored_dir/\n")
        ignored_file = self.p_path / "ignored_file.txt"
        ignored_file.write_text("file content")
        ignored_dir = self.p_path / "ignored_dir"
        ignored_dir.mkdir()
        (ignored_dir / "child.txt").write_text("child content")

        slug = str(self.p_path.resolve()).replace("/", "_").lstrip("_")
        storage_masked = fake_home / ".acli" / "projects" / slug / "gitignore_masked"

        with patch("pathlib.Path.home", return_value=fake_home), patch(
            "sys.argv", ["acli", str(self.p_path), "--gitignore-mode", "mask"]
        ), patch("sys.exit"):
            main()

        cmd = mock_run.call_args.args[0]
        self.assertIn(f"{storage_masked / 'ignored_file.txt'}:{ignored_file}", cmd)
        self.assertIn(f"{storage_masked / 'ignored_dir'}:{ignored_dir}", cmd)
        self.assertTrue((storage_masked / "ignored_file.txt").exists())
        self.assertTrue((storage_masked / "ignored_dir" / "child.txt").exists())

    @patch("acli.subprocess.run")
    def test_gitignore_mode_ro(self, mock_run):
        def subprocess_run_side_effect(cmd, *args, **kwargs):
            if "podman" in cmd and "images" in cmd:
                return MagicMock(stdout="REPOSITORY TAG IMAGE ID CREATED SIZE\nagcli-base latest 12345 2 hours ago 1GB\n", returncode=0)
            elif "git" in cmd and "ls-files" in cmd:
                return MagicMock(stdout="ignored_file.txt\nignored_dir/\n", returncode=0)
            elif "cp" in cmd or "rsync" in cmd:
                return MagicMock(returncode=1)
            return MagicMock(stdout="", returncode=0)

        mock_run.side_effect = subprocess_run_side_effect

        fake_home = self.p_path / "fake_home"
        fake_home.mkdir()

        (self.p_path / ".gitignore").write_text("ignored_file.txt\nignored_dir/\n")
        ignored_file = self.p_path / "ignored_file.txt"
        ignored_file.touch()
        ignored_dir = self.p_path / "ignored_dir"
        ignored_dir.mkdir()

        with patch("pathlib.Path.home", return_value=fake_home), patch(
            "sys.argv", ["acli", str(self.p_path), "--gitignore-mode", "ro"]
        ), patch("sys.exit"):
            main()

        cmd = mock_run.call_args.args[0]
        self.assertIn(f"{ignored_file}:{ignored_file}:ro", cmd)
        self.assertIn(f"{ignored_dir}:{ignored_dir}:ro", cmd)

    @patch("acli.subprocess.run")
    def test_gitignore_mode_rw(self, mock_run):
        def subprocess_run_side_effect(cmd, *args, **kwargs):
            if "podman" in cmd and "images" in cmd:
                return MagicMock(stdout="REPOSITORY TAG IMAGE ID CREATED SIZE\nagcli-base latest 12345 2 hours ago 1GB\n", returncode=0)
            elif "git" in cmd and "ls-files" in cmd:
                return MagicMock(stdout="ignored_file.txt\nignored_dir/\n", returncode=0)
            elif "cp" in cmd or "rsync" in cmd:
                return MagicMock(returncode=1)
            return MagicMock(stdout="", returncode=0)

        mock_run.side_effect = subprocess_run_side_effect

        fake_home = self.p_path / "fake_home"
        fake_home.mkdir()

        (self.p_path / ".gitignore").write_text("ignored_file.txt\nignored_dir/\n")
        ignored_file = self.p_path / "ignored_file.txt"
        ignored_file.touch()
        ignored_dir = self.p_path / "ignored_dir"
        ignored_dir.mkdir()

        with patch("pathlib.Path.home", return_value=fake_home), patch(
            "sys.argv", ["acli", str(self.p_path), "--gitignore-mode", "rw"]
        ), patch("sys.exit"):
            main()

        cmd = mock_run.call_args.args[0]
        self.assertNotIn(f"/dev/null:{ignored_file}", cmd)
        self.assertNotIn(f"{ignored_file}:{ignored_file}:ro", cmd)
        self.assertNotIn(str(ignored_dir), cmd)

    @patch("acli.subprocess.run")
    def test_check_userns_supported(self, mock_run):
        # Stop global userns patcher to test the real implementation
        self.userns_patcher.stop()
        try:
            from acli import check_userns_supported
            mock_run.side_effect = None

            # When subprocess returns 0
            mock_run.return_value = MagicMock(returncode=0)
            self.assertTrue(check_userns_supported("keep-id:uid=0,gid=0"))

            # When subprocess returns non-zero
            mock_run.return_value = MagicMock(returncode=1)
            self.assertFalse(check_userns_supported("keep-id:uid=0,gid=0"))

            # When subprocess raises exception
            mock_run.side_effect = Exception("error")
            self.assertFalse(check_userns_supported("keep-id:uid=0,gid=0"))
        finally:
            # Restart the patcher so other tests are unaffected
            self.mock_userns_supported = self.userns_patcher.start()

    def test_filter_mounts(self):
        from acli import filter_mounts

        mounted = set()
        mounts_list = [
            "-v", "/host/path1:/container/path1:ro",
            "-v", "/host/path2:/container/path1",
            "-v", "/host/path3:/container/path2",
            "--tmpfs", "/container/path2",
            "-e", "SOME_ENV=1",
            "-v", "/host/path4:/container/path4"
        ]

        result = filter_mounts(mounts_list, mounted)
        expected = [
            "-v", "/host/path1:/container/path1:ro",
            "-v", "/host/path3:/container/path2",
            "-e", "SOME_ENV=1",
            "-v", "/host/path4:/container/path4"
        ]
        self.assertEqual(result, expected)
        self.assertIn(str(Path("/container/path1").resolve()), mounted)
        self.assertIn(str(Path("/container/path2").resolve()), mounted)
        self.assertIn(str(Path("/container/path4").resolve()), mounted)

    @patch("acli.subprocess.run")
    def test_main_apt_capabilities(self, mock_run):
        mock_run.return_value = MagicMock(stdout="agcli-base latest\nheader line\n", returncode=0)
        fake_home = self.p_path / "fake_home"
        fake_home.mkdir()

        with patch("pathlib.Path.home", return_value=fake_home):
            with patch("sys.argv", ["acli", str(self.p_path)]):
                with patch("sys.exit") as mock_exit:
                    main()
                    mock_exit.assert_called_once_with(0)

        run_cmd = next(
            call_args[0][0]
            for call_args in mock_run.call_args_list
            if len(call_args[0][0]) >= 2 and call_args[0][0][0] == "podman" and call_args[0][0][1] == "run"
        )
        self.assertIn("--cap-drop=ALL", run_cmd)
        self.assertIn("--security-opt=no-new-privileges", run_cmd)
        for cap in ("CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID"):
            self.assertIn(f"--cap-add={cap}", run_cmd)

    @patch("acli.subprocess.run")
    def test_main_proxy_cli_and_env(self, mock_run):
        captured_configs = []
        captured_temp_dirs = []

        def run_side_effect(cmd, *args, **kwargs):
            if "podman" in cmd and "images" in cmd:
                return MagicMock(stdout="agcli-base latest\nheader line\n", returncode=0)
            if len(cmd) >= 2 and cmd[0] == "podman" and cmd[1] == "run":
                for idx, arg in enumerate(cmd):
                    if arg == "-v" and idx + 1 < len(cmd):
                        val = cmd[idx + 1]
                        if f":{CONTAINER_PROXY_CONFIG}:ro" in val:
                            host_cfg = Path(val.split(":", 1)[0])
                            captured_temp_dirs.append(host_cfg.parent)
                            captured_configs.append(json.loads(host_cfg.read_text(encoding="utf-8")))
            return MagicMock(stdout="", returncode=0)

        mock_run.side_effect = run_side_effect
        fake_home = self.p_path / "fake_home"
        fake_home.mkdir()

        def get_podman_run_cmd():
            for call_args in mock_run.call_args_list:
                args_list = call_args[0][0]
                if len(args_list) >= 2 and args_list[0] == "podman" and args_list[1] == "run":
                    return args_list
            return None

        # Case 1: --proxy on CLI with HTTP proxy + auth
        mock_run.reset_mock()
        captured_configs.clear()
        captured_temp_dirs.clear()
        with patch("pathlib.Path.home", return_value=fake_home):
            with patch(
                "sys.argv",
                ["acli", str(self.p_path), "--proxy", "http://alice:secret@127.0.0.1:8080"],
            ):
                with patch("sys.exit") as mock_exit:
                    main()
                    mock_exit.assert_called_once_with(0)

        cmd = get_podman_run_cmd()
        self.assertIsNotNone(cmd)
        self.assertIn("--network=none", cmd)
        self.assertIn("--http-proxy=false", cmd)
        self.assertNotIn("--dns=none", cmd)
        # Credentials must not leak into podman run argv
        self.assertFalse(any("alice:secret" in arg for arg in cmd))
        self.assertTrue(any(arg.endswith(f":{CONTAINER_PROXY_SOCKET}") for arg in cmd))
        self.assertTrue(any(arg.endswith(f":{CONTAINER_PROXY_SCRIPT}:ro") for arg in cmd))
        self.assertTrue(any(arg.endswith(f":{CONTAINER_PROXY_CONFIG}:ro") for arg in cmd))
        self.assertEqual(cmd[-3:-1], ["sh", "-c"])
        self.assertIn(CONTAINER_PROXY_SCRIPT, cmd[-1])
        self.assertEqual(len(captured_configs), 1)
        self.assertEqual(captured_configs[0]["scheme"], "http")
        self.assertEqual(captured_configs[0]["host"], "127.0.0.1")
        self.assertEqual(captured_configs[0]["userinfo"], "alice:secret")
        self.assertEqual(captured_configs[0]["socket"], CONTAINER_PROXY_SOCKET)
        # Temp dir must be cleaned up after podman run finishes
        self.assertFalse(captured_temp_dirs[0].exists())

        # Case 2: ACLI_PROXY env var with https proxy hostname adds --add-host
        mock_run.reset_mock()
        captured_configs.clear()
        captured_temp_dirs.clear()
        with patch("pathlib.Path.home", return_value=fake_home):
            with patch.dict(os.environ, {"ACLI_PROXY": "https://proxy.corp.local:8443"}):
                with patch("sys.argv", ["acli", str(self.p_path)]):
                    with patch("sys.exit") as mock_exit:
                        main()
                        mock_exit.assert_called_once_with(0)

        cmd = get_podman_run_cmd()
        self.assertIn("--network=none", cmd)
        self.assertIn("--add-host=proxy.corp.local:127.0.0.1", cmd)
        self.assertEqual(captured_configs[0]["scheme"], "https")
        self.assertEqual(captured_configs[0]["host"], "proxy.corp.local")
        self.assertFalse(captured_temp_dirs[0].exists())

        # Case 3: CLI --proxy "" overrides and disables ACLI_PROXY
        mock_run.reset_mock()
        with patch("pathlib.Path.home", return_value=fake_home):
            with patch.dict(os.environ, {"ACLI_PROXY": "http://127.0.0.1:8080"}):
                with patch("sys.argv", ["acli", str(self.p_path), "--proxy", ""]):
                    with patch("sys.exit") as mock_exit:
                        main()
                        mock_exit.assert_called_once_with(0)

        cmd = get_podman_run_cmd()
        self.assertNotIn("--network=none", cmd)
        self.assertEqual(cmd[-1], "bash")

        # Case 4: CLI --proxy overrides ACLI_PROXY with socks5 -> socks5h
        mock_run.reset_mock()
        captured_configs.clear()
        captured_temp_dirs.clear()
        with patch("pathlib.Path.home", return_value=fake_home):
            with patch.dict(os.environ, {"ACLI_PROXY": "http://127.0.0.1:8080"}):
                with patch(
                    "sys.argv",
                    ["acli", str(self.p_path), "--proxy", "socks5://127.0.0.1:1080"],
                ):
                    with patch("sys.exit") as mock_exit:
                        main()
                        mock_exit.assert_called_once_with(0)

        self.assertEqual(captured_configs[0]["scheme"], "socks5h")
        self.assertFalse(captured_temp_dirs[0].exists())

    @patch("acli.subprocess.run")
    def test_main_proxy_invalid_and_conflicting_opts(self, mock_run):
        mock_run.return_value = MagicMock(stdout="agcli-base latest\nheader line\n", returncode=0)

        with patch("sys.argv", ["acli", str(self.p_path), "--proxy", "ftp://127.0.0.1:21"]):
            with self.assertRaises(SystemExit) as cm:
                main()
            self.assertEqual(cm.exception.code, 2)

        for conflicting in (
            "--network host",
            "--network=bridge",
            "--net host",
            "--net=slirp4netns",
            "--http-proxy=true",
            "--dns 8.8.8.8",
        ):
            with patch(
                "sys.argv",
                [
                    "acli",
                    str(self.p_path),
                    "--proxy",
                    "http://127.0.0.1:8080",
                    f"--container-opts={conflicting}",
                ],
            ), patch("sys.stderr", new_callable=MagicMock) as mock_stderr:
                with self.assertRaises(SystemExit) as cm:
                    main()
                self.assertEqual(cm.exception.code, 2)
                stderr_output = "".join(
                    call_args.args[0] for call_args in mock_stderr.write.call_args_list
                )
                self.assertIn("cannot be used with --proxy", stderr_output)

    @patch("acli.subprocess.run")
    def test_main_tinyproxy_cli_and_env(self, mock_run):
        captured_bridge_configs = []

        def run_side_effect(cmd, *args, **kwargs):
            if "podman" in cmd and "images" in cmd:
                return MagicMock(stdout="agcli-base latest\nheader line\n", returncode=0)
            if len(cmd) >= 2 and cmd[0] == "podman" and cmd[1] == "run":
                for idx, arg in enumerate(cmd):
                    if arg == "-v" and idx + 1 < len(cmd):
                        val = cmd[idx + 1]
                        if f":{CONTAINER_PROXY_CONFIG}:ro" in val:
                            host_cfg = Path(val.split(":", 1)[0])
                            captured_bridge_configs.append(
                                json.loads(host_cfg.read_text(encoding="utf-8"))
                            )
            return MagicMock(stdout="", returncode=0)

        mock_run.side_effect = run_side_effect
        fake_home = self.p_path / "fake_home"
        fake_home.mkdir()

        def get_podman_run_cmd():
            for call_args in mock_run.call_args_list:
                args_list = call_args[0][0]
                if len(args_list) >= 2 and args_list[0] == "podman" and args_list[1] == "run":
                    return args_list
            return None

        # Case 1: --tinyproxy with presets + machine.localhost:80
        mock_run.reset_mock()
        captured_bridge_configs.clear()
        with patch("pathlib.Path.home", return_value=fake_home), patch(
            "acli.TinyproxyServer"
        ) as mock_tp_cls:
            tp_instance = MagicMock()
            tp_instance.port = 18888
            mock_tp_cls.return_value.__enter__.return_value = tp_instance
            with patch(
                "sys.argv",
                [
                    "acli",
                    str(self.p_path),
                    "--tinyproxy",
                    "apt,github,npm,pypi,cargo,machine.localhost:80",
                ],
            ):
                with patch("sys.exit") as mock_exit:
                    main()
                    mock_exit.assert_called_once_with(0)

        tp_cfg = mock_tp_cls.call_args.args[0]
        self.assertEqual(tp_cfg.connect_ports, (80, 443))
        self.assertIn(r"^machine\.localhost$", tp_cfg.filter_patterns)
        self.assertIn(r"^deb\.debian\.org$", tp_cfg.filter_patterns)
        self.assertIn(r"^github\.com$", tp_cfg.filter_patterns)
        self.assertIn(r"^registry\.npmjs\.org$", tp_cfg.filter_patterns)
        self.assertIn(r"^pypi\.org$", tp_cfg.filter_patterns)
        self.assertIn(r"^crates\.io$", tp_cfg.filter_patterns)

        cmd = get_podman_run_cmd()
        self.assertIn("--network=none", cmd)
        self.assertIn("--http-proxy=false", cmd)
        self.assertNotIn("--dns=none", cmd)
        self.assertEqual(captured_bridge_configs[0]["no_proxy"], "127.0.0.1,::1")

        # Case 2: bare --tinyproxy (no options -> unfiltered tinyproxy)
        mock_run.reset_mock()
        captured_bridge_configs.clear()
        with patch("pathlib.Path.home", return_value=fake_home), patch(
            "acli.TinyproxyServer"
        ) as mock_tp_cls:
            tp_instance = MagicMock()
            tp_instance.port = 18889
            mock_tp_cls.return_value.__enter__.return_value = tp_instance
            with patch("sys.argv", ["acli", str(self.p_path), "--tinyproxy"]):
                with patch("sys.exit") as mock_exit:
                    main()
                    mock_exit.assert_called_once_with(0)

        tp_cfg = mock_tp_cls.call_args.args[0]
        self.assertEqual(tp_cfg.filter_patterns, ())
        self.assertEqual(tp_cfg.connect_ports, (443,))
        self.assertEqual(captured_bridge_configs[0]["no_proxy"], "localhost,127.0.0.1,::1")

        # Case 3: ACLI_TINYPROXY="true" and ACLI_TINYPROXY="apt,pypi" and ACLI_TINYPROXY="false"
        mock_run.reset_mock()
        with patch("pathlib.Path.home", return_value=fake_home), patch(
            "acli.TinyproxyServer"
        ) as mock_tp_cls:
            tp_instance = MagicMock()
            tp_instance.port = 18890
            mock_tp_cls.return_value.__enter__.return_value = tp_instance
            with patch.dict(os.environ, {"ACLI_TINYPROXY": "true"}):
                with patch("sys.argv", ["acli", str(self.p_path)]):
                    with patch("sys.exit") as mock_exit:
                        main()
                        mock_exit.assert_called_once_with(0)
            self.assertEqual(mock_tp_cls.call_args.args[0].filter_patterns, ())

        mock_run.reset_mock()
        with patch("pathlib.Path.home", return_value=fake_home), patch(
            "acli.TinyproxyServer"
        ) as mock_tp_cls:
            with patch.dict(os.environ, {"ACLI_TINYPROXY": "false"}):
                with patch("sys.argv", ["acli", str(self.p_path)]):
                    with patch("sys.exit") as mock_exit:
                        main()
                        mock_exit.assert_called_once_with(0)
            mock_tp_cls.assert_not_called()
            self.assertNotIn("--network=none", get_podman_run_cmd())

    @patch("acli.subprocess.run")
    def test_main_tinyproxy_errors_and_conflicts(self, mock_run):
        mock_run.return_value = MagicMock(stdout="agcli-base latest\nheader line\n", returncode=0)

        # Mutual exclusion on CLI
        with patch(
            "sys.argv",
            ["acli", str(self.p_path), "--proxy", "http://127.0.0.1:8080", "--tinyproxy"],
        ):
            with self.assertRaises(SystemExit) as cm:
                main()
            self.assertEqual(cm.exception.code, 2)

        # Mutual exclusion via env vars
        with patch.dict(
            os.environ,
            {"ACLI_PROXY": "http://127.0.0.1:8080", "ACLI_TINYPROXY": "apt"},
        ):
            with patch("sys.argv", ["acli", str(self.p_path)]):
                with self.assertRaises(SystemExit) as cm:
                    main()
                self.assertEqual(cm.exception.code, 2)

        # Unknown preset
        with patch("sys.argv", ["acli", str(self.p_path), "--tinyproxy", "unknownpreset"]):
            with self.assertRaises(SystemExit) as cm:
                main()
            self.assertEqual(cm.exception.code, 2)

        # Conflicting --container-opts
        with patch(
            "sys.argv",
            [
                "acli",
                str(self.p_path),
                "--tinyproxy",
                "apt",
                "--container-opts=--network=host",
            ],
        ):
            with self.assertRaises(SystemExit) as cm:
                main()
            self.assertEqual(cm.exception.code, 2)

        # Failing to start tinyproxy container exits with code 1
        with patch("acli.TinyproxyServer.start", side_effect=RuntimeError("build failed")):
            with patch("sys.argv", ["acli", str(self.p_path), "--tinyproxy", "apt"]):
                with self.assertRaises(SystemExit) as cm:
                    main()
                self.assertEqual(cm.exception.code, 1)

    @patch("acli.subprocess.run")
    def test_main_pi_llama_url(self, mock_run):
        captured_models = []
        captured_tmp_dirs = []
        captured_proxy_cfgs = []

        def run_side_effect(cmd, *args, **kwargs):
            if "podman" in cmd and "images" in cmd:
                return MagicMock(stdout="agcli-base latest\nheader line\n", returncode=0)
            if len(cmd) >= 2 and cmd[0] == "podman" and cmd[1] == "run":
                for idx, arg in enumerate(cmd):
                    if arg == "-v" and idx + 1 < len(cmd):
                        val = cmd[idx + 1]
                        if val.endswith("/.pi/agent/models.json:ro"):
                            host_file = Path(val.split(":", 1)[0])
                            captured_tmp_dirs.append(host_file.parent)
                            captured_models.append(json.loads(host_file.read_text(encoding="utf-8")))
                        elif f":{CONTAINER_PROXY_CONFIG}:ro" in val:
                            host_cfg = Path(val.split(":", 1)[0])
                            captured_proxy_cfgs.append(
                                json.loads(host_cfg.read_text(encoding="utf-8"))
                            )
            return MagicMock(stdout="", returncode=0)

        mock_run.side_effect = run_side_effect
        fake_home = self.p_path / "fake_home"
        pi_agent = fake_home / ".pi" / "agent"
        pi_agent.mkdir(parents=True)
        host_models = pi_agent / "models.json"
        host_models.write_text('{"providers": {"host": true}}', encoding="utf-8")

        # Case 1: CLI --pi-llama-url mounts read-only models.json and does NOT clobber host models.json
        with patch("pathlib.Path.home", return_value=fake_home), patch.dict(
            os.environ, {}, clear=False
        ):
            os.environ.pop("LLAMA_API_KEY", None)
            with patch(
                "sys.argv",
                [
                    "acli",
                    str(self.p_path),
                    "--tools",
                    "pi",
                    "--persistence",
                    "global",
                    "--pi-llama-url=http://machine.localhost:80/v1",
                ],
            ):
                with patch("sys.exit") as mock_exit:
                    main()
                    mock_exit.assert_called_once_with(0)

        self.assertEqual(len(captured_models), 1)
        self.assertEqual(
            captured_models[0],
            {
                "$schema": "https://pi.dev/schemas/models.schema.json",
                "providers": {
                    "ollama": {
                        "baseUrl": "http://machine.localhost:80/v1",
                        "api": "openai-completions",
                        "apiKey": "ollama",
                        "models": [{"id": "llama-model"}],
                    }
                },
            },
        )
        # Host models.json must remain untouched and temp dir must be cleaned up
        self.assertEqual(host_models.read_text(encoding="utf-8"), '{"providers": {"host": true}}')
        self.assertFalse(captured_tmp_dirs[0].exists())

        # Case 2: Combined with --tinyproxy "apt,github" automatically allows llama host:port & adjusts NO_PROXY
        captured_models.clear()
        captured_tmp_dirs.clear()
        captured_proxy_cfgs.clear()
        with patch("pathlib.Path.home", return_value=fake_home), patch(
            "acli.TinyproxyServer"
        ) as mock_tp_cls, patch.dict(os.environ, {"LLAMA_API_KEY": "secret-tok"}):
            tp_instance = MagicMock()
            tp_instance.port = 18899
            mock_tp_cls.return_value.__enter__.return_value = tp_instance
            with patch(
                "sys.argv",
                [
                    "acli",
                    str(self.p_path),
                    "--tinyproxy",
                    "apt,github",
                    "--pi-llama-url",
                    "http://machine.localhost:8080/v1",
                ],
            ):
                with patch("sys.exit") as mock_exit:
                    main()
                    mock_exit.assert_called_once_with(0)

        tp_cfg = mock_tp_cls.call_args.args[0]
        self.assertIn(r"^machine\.localhost$", tp_cfg.filter_patterns)
        self.assertIn(8080, tp_cfg.connect_ports)
        self.assertEqual(captured_proxy_cfgs[0]["no_proxy"], "127.0.0.1,::1")
        self.assertEqual(captured_models[0]["providers"]["ollama"]["apiKey"], "secret-tok")
        self.assertFalse(captured_tmp_dirs[0].exists())

        # Case 3: ACLI_PI_LLAMA_URL env var works and invalid URL exits with code 2
        captured_models.clear()
        with patch("pathlib.Path.home", return_value=fake_home), patch.dict(
            os.environ, {"ACLI_PI_LLAMA_URL": "https://llama.example.com/v1"}
        ):
            with patch("sys.argv", ["acli", str(self.p_path)]):
                with patch("sys.exit") as mock_exit:
                    main()
                    mock_exit.assert_called_once_with(0)
        self.assertEqual(
            captured_models[0]["providers"]["ollama"]["baseUrl"],
            "https://llama.example.com/v1",
        )

        with patch("sys.argv", ["acli", str(self.p_path), "--pi-llama-url", "ftp://bad:21"]):
            with self.assertRaises(SystemExit) as cm:
                main()
            self.assertEqual(cm.exception.code, 2)

    @patch("acli.subprocess.run")
    def test_main_entrypoint_block(self, mock_run):
        mock_run.return_value = MagicMock(stdout="agcli-base latest\nheader line\n", returncode=0)
        acli_path = Path("/home/adam/Projekty/Python/acli/acli.py")
        with patch("sys.argv", ["acli", str(self.p_path)]):
            with patch("sys.exit"):
                runpy.run_path(str(acli_path), run_name="__main__")


class TestProxySupport(unittest.TestCase):
    def test_parse_proxy_url_valid_cases(self):
        cfg = parse_proxy_url("http://127.0.0.1:8080")
        self.assertEqual(cfg.scheme, "http")
        self.assertEqual(cfg.container_scheme, "http")
        self.assertEqual(cfg.host, "127.0.0.1")
        self.assertEqual(cfg.port, 8080)
        self.assertEqual(cfg.userinfo, "")
        self.assertEqual(cfg.container_host, "127.0.0.1")
        self.assertIsNone(cfg.add_host)

        # Shorthand without scheme defaults to http
        cfg_short = parse_proxy_url("127.0.0.1:3128")
        self.assertEqual(cfg_short.scheme, "http")
        self.assertEqual(cfg_short.host, "127.0.0.1")
        self.assertEqual(cfg_short.port, 3128)

        # IPv6 shorthand and full URL
        cfg_v6 = parse_proxy_url("[::1]:8080")
        self.assertEqual(cfg_v6.host, "::1")
        self.assertEqual(cfg_v6.port, 8080)
        self.assertEqual(cfg_v6.container_host, "127.0.0.1")

        # Default ports
        self.assertEqual(parse_proxy_url("http://proxy.example.com/").port, 80)
        self.assertEqual(parse_proxy_url("https://proxy.example.com").port, 443)
        self.assertEqual(parse_proxy_url("socks5://proxy.example.com").port, 1080)
        self.assertEqual(parse_proxy_url("socks4://proxy.example.com").port, 1080)

        # Credentials preserved without re-encoding
        cfg_auth = parse_proxy_url("http://user:p%40ss@proxy.example.com:8888")
        self.assertEqual(cfg_auth.userinfo, "user:p%40ss")
        self.assertEqual(cfg_auth.host, "proxy.example.com")
        self.assertEqual(cfg_auth.port, 8888)

        # HTTPS proxy hostname maps via --add-host, IP/localhost do not
        cfg_https_host = parse_proxy_url("https://proxy.corp.local:8443")
        self.assertEqual(cfg_https_host.container_host, "proxy.corp.local")
        self.assertEqual(cfg_https_host.add_host, "proxy.corp.local:127.0.0.1")

        cfg_https_localhost = parse_proxy_url("https://localhost:8443")
        self.assertEqual(cfg_https_localhost.container_host, "localhost")
        self.assertIsNone(cfg_https_localhost.add_host)

        cfg_https_ip = parse_proxy_url("https://10.0.0.5:8443")
        self.assertEqual(cfg_https_ip.container_host, "127.0.0.1")
        self.assertIsNone(cfg_https_ip.add_host)

        # SOCKS schemes upgrade to remote DNS variants under --network=none
        self.assertEqual(parse_proxy_url("socks5://127.0.0.1:1080").container_scheme, "socks5h")
        self.assertEqual(parse_proxy_url("socks5h://127.0.0.1:1080").container_scheme, "socks5h")
        self.assertEqual(parse_proxy_url("socks4://127.0.0.1:1080").container_scheme, "socks4a")
        self.assertEqual(parse_proxy_url("socks4a://127.0.0.1:1080").container_scheme, "socks4a")

    def test_parse_proxy_url_invalid_cases(self):
        invalid_urls = [
            "",
            "   ",
            "ftp://127.0.0.1:21",
            "http://",
            "http://:8080",
            "http://127.0.0.1:0",
            "http://127.0.0.1:65536",
            "http://127.0.0.1:notaport",
            "http://127.0.0.1:8080/path",
            "http://127.0.0.1:8080?foo=bar",
            "http://127.0.0.1:8080#frag",
            "http://bad host:8080",
        ]
        for url in invalid_urls:
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    parse_proxy_url(url)

    def test_has_conflicting_network_opt(self):
        self.assertTrue(has_conflicting_network_opt(["--network", "host"]))
        self.assertTrue(has_conflicting_network_opt(["--network=host"]))
        self.assertTrue(has_conflicting_network_opt(["--net", "bridge"]))
        self.assertTrue(has_conflicting_network_opt(["--net=none"]))
        self.assertTrue(has_conflicting_network_opt(["--http-proxy=true"]))
        self.assertTrue(has_conflicting_network_opt(["--dns=1.1.1.1"]))
        self.assertFalse(has_conflicting_network_opt(["-v", "/dev/fuse:/dev/fuse", "--ipc", "host"]))

    def test_end_to_end_host_bridge_and_container_forwarder(self):
        received_requests = []

        class MockProxyHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                received_requests.append(
                    (self.path, self.headers.get("Proxy-Authorization"))
                )
                body = f"proxied:{self.path}".encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = HTTPServer(("127.0.0.1", 0), MockProxyHandler)
        proxy_port = server.server_address[1]
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()

        try:
            cfg = parse_proxy_url(f"http://bob:pw123@127.0.0.1:{proxy_port}")
            with HostProxyBridge(cfg) as bridge:
                self.assertEqual(bridge.temp_dir.stat().st_mode & 0o777, 0o700)
                self.assertTrue(bridge.socket_path.exists())
                self.assertTrue(bridge.forwarder_path.is_file())
                self.assertTrue(bridge.config_path.is_file())

                # Write a test config using the host-side socket path and a python probe command
                probe_code = (
                    "import json, os, urllib.request; "
                    "req = urllib.request.Request('http://example.invalid/hello'); "
                    "resp = urllib.request.urlopen(req, timeout=5).read().decode(); "
                    "print(json.dumps({"
                    "'body': resp, "
                    "'HTTP_PROXY': os.environ.get('HTTP_PROXY'), "
                    "'http_proxy': os.environ.get('http_proxy'), "
                    "'HTTPS_PROXY': os.environ.get('HTTPS_PROXY'), "
                    "'https_proxy': os.environ.get('https_proxy'), "
                    "'ALL_PROXY': os.environ.get('ALL_PROXY'), "
                    "'all_proxy': os.environ.get('all_proxy'), "
                    "'NO_PROXY': os.environ.get('NO_PROXY'), "
                    "'no_proxy': os.environ.get('no_proxy'), "
                    "'NODE_USE_ENV_PROXY': os.environ.get('NODE_USE_ENV_PROXY')"
                    "}))"
                )
                test_cfg_path = bridge.temp_dir / "test_config.json"
                test_cfg_path.write_text(
                    json.dumps(
                        {
                            "socket": str(bridge.socket_path),
                            "scheme": cfg.container_scheme,
                            "host": cfg.container_host,
                            "userinfo": cfg.userinfo,
                            "exec": [sys.executable, "-c", probe_code],
                        }
                    ),
                    encoding="utf-8",
                )

                proc = subprocess.run(
                    [sys.executable, str(bridge.forwarder_path), str(test_cfg_path)],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                result = json.loads(proc.stdout.strip())
                self.assertEqual(result["body"], "proxied:http://example.invalid/hello")
                self.assertTrue(result["HTTP_PROXY"].startswith("http://bob:pw123@127.0.0.1:"))
                for var in ("http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
                    self.assertEqual(result[var], result["HTTP_PROXY"])
                self.assertEqual(result["NO_PROXY"], "localhost,127.0.0.1,::1")
                self.assertEqual(result["no_proxy"], "localhost,127.0.0.1,::1")
                self.assertEqual(result["NODE_USE_ENV_PROXY"], "1")
                self.assertEqual(len(received_requests), 1)
                self.assertEqual(received_requests[0][0], "http://example.invalid/hello")
                # Basic base64("bob:pw123") == "Ym9iOnB3MTIz"
                self.assertEqual(received_requests[0][1], "Basic Ym9iOnB3MTIz")
                temp_dir_ref = bridge.temp_dir

            self.assertFalse(temp_dir_ref.exists())
        finally:
            server.shutdown()
            server.server_close()

    def test_host_bridge_half_close_and_concurrent_connections(self):
        def handle_echo(conn):
            try:
                chunks = []
                while True:
                    data = conn.recv(4096)
                    if not data:
                        break
                    chunks.append(data)
                conn.sendall(b"ECHO:" + b"".join(chunks))
            finally:
                conn.close()

        tcp_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        tcp_srv.bind(("127.0.0.1", 0))
        tcp_srv.listen(16)
        tcp_port = tcp_srv.getsockname()[1]
        stop = threading.Event()

        def accept_tcp():
            while not stop.is_set():
                try:
                    c, _ = tcp_srv.accept()
                except OSError:
                    break
                threading.Thread(target=handle_echo, args=(c,), daemon=True).start()

        threading.Thread(target=accept_tcp, daemon=True).start()
        try:
            cfg = parse_proxy_url(f"http://127.0.0.1:{tcp_port}")
            with HostProxyBridge(cfg) as bridge:
                results = []

                def worker(idx):
                    payload = f"msg-{idx}".encode("utf-8")
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                        s.connect(str(bridge.socket_path))
                        s.sendall(payload)
                        # Half-close write direction; server should still return response
                        s.shutdown(socket.SHUT_WR)
                        resp = b""
                        while True:
                            chunk = s.recv(4096)
                            if not chunk:
                                break
                            resp += chunk
                        results.append((idx, resp))

                threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=5)

                self.assertEqual(len(results), 6)
                for idx, resp in results:
                    self.assertEqual(resp, f"ECHO:msg-{idx}".encode("utf-8"))
        finally:
            stop.set()
            tcp_srv.close()


class TestTinyproxySupport(unittest.TestCase):
    def test_parse_tinyproxy_spec_empty(self):
        cfg = parse_tinyproxy_spec("")
        self.assertEqual(cfg.filter_patterns, ())
        self.assertEqual(cfg.connect_ports, (443,))
        self.assertEqual(cfg.allowed_hosts, ())

    def test_parse_tinyproxy_spec_presets_and_domain_port(self):
        cfg = parse_tinyproxy_spec("apt,github,npm,pypi,cargo,machine.localhost:80")
        self.assertEqual(cfg.connect_ports, (80, 443))

        def matches(host: str) -> bool:
            return any(re.search(pat, host, re.IGNORECASE) for pat in cfg.filter_patterns)

        # Allowed hosts across all requested sources + explicit domain
        for host in (
            "deb.debian.org",
            "security.debian.org",
            "github.com",
            "api.github.com",
            "objects.githubusercontent.com",
            "codeload.github.com",
            "registry.npmjs.org",
            "nodejs.org",
            "pypi.org",
            "files.pythonhosted.org",
            "crates.io",
            "index.crates.io",
            "static.crates.io",
            "static.rust-lang.org",
            "machine.localhost",
        ):
            with self.subTest(allowed=host):
                self.assertTrue(matches(host))

        # Disallowed lookalikes and arbitrary domains
        for host in (
            "evilgithub.com",
            "github.com.evil.com",
            "notpypi.org",
            "other.localhost",
            "example.com",
        ):
            with self.subTest(blocked=host):
                self.assertFalse(matches(host))

    def test_parse_tinyproxy_spec_custom_rules_and_all_presets(self):
        # Single domain:port should only open that port
        cfg_only = parse_tinyproxy_spec("machine.localhost:80")
        self.assertEqual(cfg_only.connect_ports, (80,))
        self.assertEqual(cfg_only.filter_patterns, (r"^machine\.localhost$",))

        # Wildcard, IPv4, IPv6, single-label with port, http(s):// prefixes
        cfg_custom = parse_tinyproxy_spec(
            "*.internal.corp:8443,192.168.1.50:8080,[::1]:9000,llama:8081,http://plain.local,https://sec.local"
        )
        self.assertEqual(cfg_custom.connect_ports, (80, 443, 8080, 8081, 8443, 9000))
        self.assertIn(r"\.internal\.corp$", cfg_custom.filter_patterns)
        self.assertIn(r"^192\.168\.1\.50$", cfg_custom.filter_patterns)
        self.assertIn(r"^::1$", cfg_custom.filter_patterns)
        self.assertIn(r"^\[::1\]$", cfg_custom.filter_patterns)
        self.assertIn(r"^llama$", cfg_custom.filter_patterns)
        self.assertIn(r"^plain\.local$", cfg_custom.filter_patterns)
        self.assertIn(r"^sec\.local$", cfg_custom.filter_patterns)

        # Every declared preset parses cleanly
        for preset_name in TINYPROXY_PRESETS:
            with self.subTest(preset=preset_name):
                p_cfg = parse_tinyproxy_spec(preset_name)
                self.assertTrue(len(p_cfg.filter_patterns) > 0)
                self.assertIn(443, p_cfg.connect_ports)

    def test_parse_tinyproxy_spec_invalid_cases(self):
        invalid_specs = [
            ", ,",
            "unknownpreset",
            "apt,githbu",
            "example.com:0",
            "example.com:65536",
            "example.com:notaport",
            "example.com/path",
            "ftp://example.com:21",
            "http://example.com/subpath",
            "bad host.com:80",
            "[::1",
            "[::1]8080",
            "..example.com",
            "-bad.example.com",
        ]
        for spec in invalid_specs:
            with self.subTest(spec=spec):
                with self.assertRaises(ValueError):
                    parse_tinyproxy_spec(spec)

    def test_compute_no_proxy(self):
        self.assertEqual(compute_no_proxy(("github.com",)), "localhost,127.0.0.1,::1")
        self.assertEqual(compute_no_proxy(("machine.localhost",)), "127.0.0.1,::1")
        self.assertEqual(compute_no_proxy(("localhost",)), "127.0.0.1,::1")
        self.assertEqual(compute_no_proxy(("127.0.0.1",)), "localhost,::1")
        self.assertEqual(compute_no_proxy(("::1",)), "localhost,127.0.0.1")
        self.assertEqual(compute_no_proxy(("machine.localhost", "127.0.0.1", "::1")), "")

    def test_build_tinyproxy_conf(self):
        conf_filtered = build_tinyproxy_conf(
            port=12345,
            connect_ports=(80, 443),
            filter_path=CONTAINER_TINYPROXY_FILTER,
        )
        self.assertIn("Port 12345", conf_filtered)
        self.assertIn("Listen 127.0.0.1", conf_filtered)
        self.assertIn("Allow 127.0.0.1", conf_filtered)
        self.assertIn("ConnectPort 80", conf_filtered)
        self.assertIn("ConnectPort 443", conf_filtered)
        self.assertIn(f'Filter "{CONTAINER_TINYPROXY_FILTER}"', conf_filtered)
        self.assertIn("FilterDefaultDeny Yes", conf_filtered)
        self.assertNotIn("LogFile", conf_filtered)
        self.assertNotIn("PidFile", conf_filtered)
        self.assertNotIn("User ", conf_filtered)

        conf_unfiltered = build_tinyproxy_conf(
            port=12345,
            connect_ports=(443,),
            filter_path=None,
        )
        self.assertNotIn("Filter ", conf_unfiltered)
        self.assertNotIn("FilterDefaultDeny", conf_unfiltered)

    @patch("tinyproxy.subprocess.run")
    def test_ensure_tinyproxy_image_present_and_build(self, mock_run):
        # Image already exists -> only podman images check
        mock_run.return_value = MagicMock(
            stdout=f"REPOSITORY TAG IMAGE ID\n{TINYPROXY_IMAGE} latest abc123\n",
            returncode=0,
        )
        ensure_tinyproxy_image(rebuild=False)
        mock_run.assert_called_once_with(
            ["podman", "images", "--filter", f"reference={TINYPROXY_IMAGE}"],
            capture_output=True,
            text=True,
        )

        # Image missing -> builds from alpine with apk add tinyproxy and commits
        mock_run.reset_mock()
        mock_run.side_effect = [
            MagicMock(stdout="REPOSITORY TAG IMAGE ID\n", returncode=0),
            MagicMock(returncode=0),  # rmi
            MagicMock(returncode=0),  # podman run alpine apk add tinyproxy
            MagicMock(returncode=0),  # podman commit
            MagicMock(returncode=0),  # podman rm -f
        ]
        ensure_tinyproxy_image(rebuild=False)
        cmds = [c.args[0] for c in mock_run.call_args_list]
        run_cmd = cmds[2]
        self.assertEqual(run_cmd[:2], ["podman", "run"])
        self.assertIn("alpine", run_cmd)
        self.assertTrue(any("apk add --no-cache tinyproxy" in arg for arg in run_cmd))
        self.assertEqual(cmds[3][0:2], ["podman", "commit"])
        self.assertEqual(cmds[3][-1], TINYPROXY_IMAGE)
        self.assertEqual(cmds[4][:3], ["podman", "rm", "-f"])

        # Build failure raises RuntimeError and still cleans up build container
        mock_run.reset_mock()
        mock_run.side_effect = [
            MagicMock(stdout="REPOSITORY TAG IMAGE ID\n", returncode=0),
            MagicMock(returncode=0),  # rmi
            MagicMock(returncode=1),  # failed build
            MagicMock(returncode=0),  # cleanup rm -f
        ]
        with self.assertRaises(RuntimeError):
            ensure_tinyproxy_image(rebuild=True)
        self.assertEqual(mock_run.call_args_list[-1].args[0][:3], ["podman", "rm", "-f"])

    def test_tinyproxy_container_end_to_end_with_mock_podman(self):
        # Intercept subprocess.Popen in tinyproxy.py to inspect the exact podman run command
        # and execute a real Python mock tinyproxy server enforcing the mounted tinyproxy.conf
        # and filter file over 127.0.0.1:<port>.
        mock_tp_dir = Path(tempfile.mkdtemp(prefix="test-mock-tp-"))
        self.addCleanup(shutil.rmtree, mock_tp_dir, True)
        mock_tp_script = mock_tp_dir / "mock_tinyproxy.py"
        mock_tp_script.write_text(
            "import re, signal, sys, urllib.parse\n"
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "conf_path, filter_host_path = sys.argv[1], sys.argv[2]\n"
            "port = None\n"
            "default_deny = False\n"
            "for line in open(conf_path):\n"
            "    line = line.strip()\n"
            "    if line.startswith('Port '):\n"
            "        port = int(line.split()[1])\n"
            "    elif line.startswith('FilterDefaultDeny '):\n"
            "        default_deny = line.split()[1].lower() == 'yes'\n"
            "patterns = [l.strip() for l in open(filter_host_path) if l.strip()] if filter_host_path else []\n"
            "class Handler(BaseHTTPRequestHandler):\n"
            "    def log_message(self, *a): pass\n"
            "    def do_GET(self):\n"
            "        host = urllib.parse.urlsplit(self.path).hostname or ''\n"
            "        allowed = (not default_deny) or any(re.search(p, host, re.I) for p in patterns)\n"
            "        if not allowed:\n"
            "            self.send_response(403)\n"
            "            self.end_headers()\n"
            "            self.wfile.write(b'Filtered')\n"
            "            return\n"
            "        body = f'tp-ok:{self.path}'.encode()\n"
            "        self.send_response(200)\n"
            "        self.send_header('Content-Length', str(len(body)))\n"
            "        self.end_headers()\n"
            "        self.wfile.write(body)\n"
            "srv = HTTPServer(('127.0.0.1', port), Handler)\n"
            "signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))\n"
            "srv.serve_forever()\n",
            encoding="utf-8",
        )

        captured_podman_cmds = []
        removed_containers = []
        real_popen = subprocess.Popen
        real_run = subprocess.run

        def fake_popen(cmd, **kwargs):
            if cmd[0] != "podman":
                return real_popen(cmd, **kwargs)
            captured_podman_cmds.append(cmd)
            host_conf = ""
            host_filter = ""
            for idx, arg in enumerate(cmd):
                if arg == "-v" and idx + 1 < len(cmd):
                    val = cmd[idx + 1]
                    if val.endswith(f":{CONTAINER_TINYPROXY_CONF}:ro"):
                        host_conf = val.split(":", 1)[0]
                    elif val.endswith(f":{CONTAINER_TINYPROXY_FILTER}:ro"):
                        host_filter = val.split(":", 1)[0]
            return real_popen([sys.executable, str(mock_tp_script), host_conf, host_filter], **kwargs)

        def fake_run(cmd, **kwargs):
            if cmd[:3] == ["podman", "rm", "-f"]:
                removed_containers.append(cmd[3])
                return MagicMock(returncode=0, stdout="")
            return real_run(cmd, **kwargs)

        tp_cfg = parse_tinyproxy_spec("apt,github,machine.localhost:80")
        no_proxy = compute_no_proxy(tp_cfg.allowed_hosts)
        self.assertEqual(no_proxy, "127.0.0.1,::1")

        with patch("tinyproxy.ensure_tinyproxy_image") as mock_ensure, patch(
            "tinyproxy.subprocess.Popen", side_effect=fake_popen
        ), patch("tinyproxy.subprocess.run", side_effect=fake_run):
            with TinyproxyServer(tp_cfg) as tp:
                mock_ensure.assert_called_once_with(image=TINYPROXY_IMAGE, rebuild=False)
                tp_temp_dir = tp.temp_dir
                tp_container_name = tp.container_name
                self.assertTrue(tp.config_path.is_file())
                self.assertTrue(tp.filter_path.is_file())

                # Verify hardened Alpine container flags
                podman_cmd = captured_podman_cmds[0]
                self.assertEqual(podman_cmd[:3], ["podman", "run", "--rm"])
                self.assertIn("--network=host", podman_cmd)
                self.assertIn("--cap-drop=ALL", podman_cmd)
                self.assertIn("--security-opt=no-new-privileges", podman_cmd)
                self.assertIn("--read-only", podman_cmd)
                self.assertIn("65534:65534", podman_cmd)
                self.assertEqual(
                    podman_cmd[-5:],
                    [TINYPROXY_IMAGE, "tinyproxy", "-d", "-c", CONTAINER_TINYPROXY_CONF],
                )
                # Config file inside container must reference in-container filter path
                conf_text = tp.config_path.read_text(encoding="utf-8")
                self.assertIn(f'Filter "{CONTAINER_TINYPROXY_FILTER}"', conf_text)

                proxy_cfg = parse_proxy_url(f"http://127.0.0.1:{tp.port}")

                with HostProxyBridge(proxy_cfg, no_proxy=no_proxy) as bridge:
                    probe_code = (
                        "import json, os, urllib.error, urllib.request\n"
                        "out = {'NO_PROXY': os.environ.get('NO_PROXY')}\n"
                        "out['machine'] = urllib.request.urlopen('http://machine.localhost:80/ping', timeout=5).read().decode()\n"
                        "out['apt'] = urllib.request.urlopen('http://deb.debian.org/debian/Release', timeout=5).read().decode()\n"
                        "try:\n"
                        "    urllib.request.urlopen('http://blocked.example.org/secret', timeout=5)\n"
                        "    out['blocked'] = 200\n"
                        "except urllib.error.HTTPError as e:\n"
                        "    out['blocked'] = e.code\n"
                        "print(json.dumps(out))\n"
                    )
                    test_cfg_path = bridge.temp_dir / "test_tp_config.json"
                    test_cfg_path.write_text(
                        json.dumps(
                            {
                                "socket": str(bridge.socket_path),
                                "scheme": proxy_cfg.container_scheme,
                                "host": proxy_cfg.container_host,
                                "userinfo": "",
                                "no_proxy": no_proxy,
                                "exec": [sys.executable, "-c", probe_code],
                            }
                        ),
                        encoding="utf-8",
                    )
                    proc = subprocess.run(
                        [sys.executable, str(bridge.forwarder_path), str(test_cfg_path)],
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                    result = json.loads(proc.stdout.strip())
                    self.assertEqual(result["NO_PROXY"], "127.0.0.1,::1")
                    self.assertEqual(result["machine"], "tp-ok:http://machine.localhost:80/ping")
                    self.assertEqual(result["apt"], "tp-ok:http://deb.debian.org/debian/Release")
                    self.assertEqual(result["blocked"], 403)

            self.assertEqual(removed_containers, [tp_container_name])
            self.assertFalse(tp_temp_dir.exists())

    def test_tinyproxy_server_failure_modes(self):
        tp_cfg = parse_tinyproxy_spec("apt")

        # Premature container exit surfaces log output and cleans up temp dir
        real_popen = subprocess.Popen

        def failing_popen(cmd, **kwargs):
            return real_popen(["sh", "-c", "echo 'bad config' >&2; exit 1"], **kwargs)

        with patch("tinyproxy.ensure_tinyproxy_image"), patch(
            "tinyproxy.subprocess.Popen", side_effect=failing_popen
        ):
            srv = TinyproxyServer(tp_cfg)
            with self.assertRaises(RuntimeError) as cm:
                srv.start()
            self.assertIn("bad config", str(cm.exception))
            self.assertIsNone(srv.temp_dir)

    def test_parse_pi_llama_url_and_build_models_json(self):
        self.assertEqual(
            parse_pi_llama_url("http://machine.localhost:80/v1"),
            ("http://machine.localhost:80/v1", "machine.localhost", 80),
        )
        self.assertEqual(
            parse_pi_llama_url("https://llama.example.com/v1"),
            ("https://llama.example.com/v1", "llama.example.com", 443),
        )
        self.assertEqual(
            parse_pi_llama_url("http://192.168.1.50:8080"),
            ("http://192.168.1.50:8080", "192.168.1.50", 8080),
        )

        for bad in ("", "ftp://host:21", "http://", "http://host:0", "http://host:70000", "http://bad host:80"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_pi_llama_url(bad)

        parsed_json = json.loads(build_pi_models_json("http://machine.localhost:80/v1"))
        self.assertEqual(parsed_json["$schema"], "https://pi.dev/schemas/models.schema.json")
        self.assertEqual(parsed_json["providers"]["ollama"]["baseUrl"], "http://machine.localhost:80/v1")
        self.assertEqual(parsed_json["providers"]["ollama"]["api"], "openai-completions")
        self.assertEqual(parsed_json["providers"]["ollama"]["apiKey"], "ollama")
        self.assertEqual(parsed_json["providers"]["ollama"]["models"], [{"id": "llama-model"}])

        # Merging host:port into unfiltered tinyproxy keeps it unfiltered
        unfiltered = merge_tinyproxy_host_port(parse_tinyproxy_spec(""), "machine.localhost", 8080)
        self.assertEqual(unfiltered.filter_patterns, ())
        self.assertEqual(unfiltered.connect_ports, (443, 8080))
        self.assertEqual(unfiltered.allowed_hosts, ("machine.localhost",))


if __name__ == "__main__":
    unittest.main()
