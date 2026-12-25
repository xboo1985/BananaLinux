#!/usr/bin/env python3
"""Run the shipped CN helper and XML updater on disposable card fixtures."""
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

LIB = Path(__file__).resolve().parents[2] / "system/rootfs/usr/libexec/banana"


class Card(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.data = root / "data"
        self.tiles = self.data / "store/tiles"
        self.conf = self.data / "banana"
        self.xml = self.tiles / "gamelist.xml"
        self.usr = root / "usr"
        self.share = self.usr / "share/banana"
        lib = self.usr / "libexec/banana"
        for path in (self.tiles, self.conf, lib, self.usr / "bin", self.share / "ons", self.share / "filemanager"):
            path.mkdir(parents=True)
        self.main = runpy.run_path(str(LIB / "cn-app"))["main"]
        g = self.main.__globals__
        self.g = g
        g.update(DATA=self.data, USR=self.usr, LIB=lib, SHARE=self.share, CONF=self.conf,
                 TILES=self.tiles, CFM=self.data / "store/apps/cananafilemanager")
        helper = lib / "cn-gamelist-sync"
        helper.write_text((LIB / helper.name).read_text().replace('"/data/', f'"{self.data}/').replace('"/usr/share/', f'"{self.usr}/share/'))
        helper.chmod(0o755)
        for app in g["APPS"]:
            for target in (lib / ("run-" + app), self.usr / "bin" / app):
                target.touch()
                target.chmod(0o755)
        for name in ("VERSION", "launch.sh", "menu.py", "start.sh", "stop.sh", "CananaFileManager.py"):
            (self.share / "filemanager" / name).write_text("bundled")
        for ext in ("so", "info"):
            (self.share / "ons" / ("onsyuri_libretro." + ext)).write_text("core")

    def test_install_update_remove(self):
        self.xml.write_text("<gameList><game><path>./Store.sh</path></game></gameList>")
        for action in ("add", "add", "del"):
            for app in [*self.g["APPS"], "onscripter"]:
                self.main(action, app)
            paths = ET.parse(self.xml).findall("game/path")
            self.assertEqual(len(paths), 1 if action == "del" else 6)
            self.assertEqual(paths[0].text, "./Store.sh")
        self.assertFalse(list(self.tiles.glob("*.sh")))
        self.assertNotIn("[ons]", (self.conf / "systems.conf").read_text())
        self.assertFalse(list((self.data / "retroarch/cores").glob("*")))

    def easy_fixture(self):
        src = self.share / "easyrpg"
        if os.environ.get("EASYRPG_FIXTURE"):
            import shutil
            shutil.copytree(os.environ["EASYRPG_FIXTURE"], src)
        else:
            for name in ("banana_ui.py", "easyrpg-menu.py", "easyrpg-picker.py", "launch.sh", "launch-game.sh",
                         "bin/commit-cache.py", "assets/gbk_table.bin", "runtime/easyrpg_libretro.so"):
                (src / name).parent.mkdir(parents=True, exist_ok=True)
                (src / name).write_bytes(b"payload")
            (src / "VERSION").write_text("0.7.1\n")
        return self.data / "store/apps/easyrpg"

    def test_easy_lifecycle(self):
        app = self.easy_fixture()
        systems = self.conf / "systems.conf"
        systems.write_text("[gba]\nname = GBA\n")
        tile = self.tiles / "EasyRPG.sh"
        core = self.data / "retroarch/cores/easyrpg_libretro.so"
        for _ in range(2):
            self.main("add", "easyrpg")
            self.assertEqual(self.g["easy_state"](), "managed")
            self.assertTrue(os.access(tile, os.X_OK))
            self.assertTrue(os.access(app / "launch-game.sh", os.X_OK))
            self.assertEqual(systems.read_text().count("[easyrpg]"), 1)
            self.assertIn("launch-game.sh %ROM%", systems.read_text())
            self.assertTrue(core.is_file())
            self.assertEqual(len(ET.parse(self.xml).findall("game")), 1)
        save = self.data / "roms/easyrpg/Save01.lsd"
        save.write_bytes(b"save")
        (app / "ui-lang.conf").write_text("zh")
        self.main("del", "easyrpg")
        self.assertEqual(save.read_bytes(), b"save")
        self.assertEqual((app / "ui-lang.conf").read_text(), "zh")
        self.assertEqual(systems.read_text(), "[gba]\nname = GBA\n")
        self.assertFalse(tile.exists() or core.exists() or (app / "launch.sh").exists())
        self.assertIsNone(self.g["easy_state"]())

    def test_easy_upgrade(self):
        app = self.easy_fixture()
        self.main("add", "easyrpg")
        (app / "VERSION").write_bytes(b"0.6.4\n")
        (app / "ui-lang.conf").write_text("zh")
        self.main("add", "easyrpg")
        self.assertEqual((app / "VERSION").read_text().strip(), "0.7.1")
        self.assertEqual((app / "ui-lang.conf").read_text(), "zh")
        (app / "store-remove.sh").touch()
        self.assertEqual(self.g["easy_state"](), "external")

    def test_easy_store_takeover(self):
        app = self.easy_fixture()
        self.main("add", "easyrpg")
        (app / "VERSION").write_text("0.7.0")
        self.assertEqual(self.g["easy_state"](), "external")
        for action in ("add", "del"):
            with self.assertRaises(ValueError):
                self.main(action, "easyrpg")
        self.assertEqual((app / "VERSION").read_text(), "0.7.0")

    def test_easy_rollback(self):
        app = self.easy_fixture()
        core = self.data / "retroarch/cores/easyrpg_libretro.so"
        core.parent.mkdir(parents=True)
        core.write_bytes(b"existing")
        self.xml.write_text("<broken>")
        with self.assertRaises(subprocess.CalledProcessError):
            self.main("add", "easyrpg")
        self.assertIsNone(self.g["easy_state"]())
        self.assertFalse((app / "launch.sh").exists())
        self.assertFalse((self.conf / "systems.conf").exists())
        self.assertEqual(core.read_bytes(), b"existing")

    def test_easy_save_migration(self):
        tool = LIB.parents[4] / "buildroot/package/banana-easyrpg/commit-cache.py"
        old, new = self.data / "cache", self.data / "stage"
        old.mkdir()
        new.mkdir()
        (old / "Save01.LSD").write_bytes(b"player")
        (new / "Save01.LSD").write_bytes(b"default")
        (new / "RPG_RT.ldb").write_bytes(b"new")
        subprocess.run(["python3", tool, new, old], check=True)
        self.assertEqual((old / "Save01.LSD").read_bytes(), b"player")
        self.assertEqual((old / "RPG_RT.ldb").read_bytes(), b"new")

    def test_ons_clocks(self):
        systems = self.conf / "systems.conf"
        self.main("migrate-ons")
        self.assertFalse(systems.exists())
        self.main("add", "onscripter")
        self.assertIn("perf = performance\n", systems.read_text())
        legacy = self.g["LEGACY_ONS"]
        prefix, suffix = "[gba]\nperf = steady\n", "[nds]\nperf = balanced\n"
        systems.write_text(prefix + legacy + suffix)
        for _ in range(2):
            self.main("migrate-ons")
            self.assertEqual(systems.read_text(), prefix + legacy + "perf = performance\n" + suffix)
        for extra in ("perf = balanced\n", "perf = steady\n", "perf =\n", "custom = yes\n"):
            original = prefix + legacy + extra + suffix
            systems.write_text(original)
            self.main("migrate-ons")
            self.assertEqual(systems.read_text(), original)

    def test_migrate(self):
        systems = self.conf / "systems.conf"
        old = self.g["HEADER"] + "ext = txt,dat,nsa,sar\nrun = " + self.g["RUN"] + " "
        systems.write_text("[gba]\n" + old + "\n[nds]\n")
        self.main("add", "onscripter")
        self.assertEqual(systems.read_text(), "[gba]\n" + self.g["STANDARD"] + "[nds]\n")
        settings = self.conf / "settings.conf"
        settings.write_text("core.ons = onsyuri-custom\n")
        self.main("del", "onscripter")
        self.assertEqual(settings.read_text(), "core.ons = onsyuri-custom\n")
        self.assertIn("[nds]", systems.read_text())

    def test_corrupt_xml(self):
        self.xml.write_text("<gameList><game>")
        tile = self.tiles / "NetBoost.sh"
        for action in ("add", "del"):
            if action == "del":
                tile.write_bytes(self.g["launcher"]("netboost"))
            with self.assertRaises(subprocess.CalledProcessError):
                self.main(action, "netboost")
            self.assertEqual(tile.exists(), action == "del")
            self.assertEqual(self.xml.read_bytes(), (self.tiles / "gamelist.xml.bak").read_bytes())

    def test_store_and_custom(self):
        path = self.tiles / "Syncthing.sh"
        path.write_text("custom")
        with self.assertRaises(ValueError):
            self.main("del", "syncthing")
        self.assertEqual(path.read_text(), "custom")
        cfm = self.g["CFM"]
        cfm.mkdir(parents=True)
        (cfm / "VERSION").write_text("1.1.0")
        (cfm / "menu.py").write_text("newer")
        self.main("add", "filemanager")
        self.assertEqual((cfm / "menu.py").read_text(), "newer")

    def test_bfm_upgrade(self):
        old = self.tiles / "BananaFileManager.sh"
        folder = self.data / "store/apps/bananafilemanager"
        folder.mkdir(parents=True)
        (folder / "BananaFileManager.py").touch()
        (folder / "private").write_text("keep")
        old.write_text(f"#!/bin/sh\nexec sh {folder}/launch.sh\n")
        self.xml.write_text("<gameList><game><path>./BananaFileManager.sh</path></game></gameList>")
        with patch("builtins.print") as output:
            self.main("status")
            output.assert_any_call("filemanager", "managed")
        self.main("add", "filemanager")
        self.main("add", "filemanager")
        self.assertFalse(old.exists())
        self.assertFalse(folder.exists())
        self.assertEqual((self.data / "store/backup/bananafilemanager/private").read_text(), "keep")
        self.assertEqual([p.text for p in ET.parse(self.xml).findall("game/path")], ["./CananaFileManager.sh"])

    def test_bfm_store_and_custom(self):
        old = self.tiles / "BananaFileManager.sh"
        old.write_bytes(self.g["store_tile"]("BananaFileManager", self.data / "store/apps/bananafilemanager"))
        custom = self.tiles / "FileManager.sh"
        custom.write_text("custom")
        cfm = self.g["CFM"]
        cfm.mkdir(parents=True)
        for name, value in (("VERSION", "1.0.27"), ("menu.py", "newer"), ("launch.sh", "newer")):
            (cfm / name).write_text(value)
        (self.tiles / "CananaFileManager.sh").write_bytes(self.g["store_tile"]("CananaFileManager", cfm))
        self.main("add", "filemanager")
        self.assertFalse(old.exists())
        self.assertEqual(custom.read_text(), "custom")
        self.assertEqual((cfm / "menu.py").read_text(), "newer")
        old.write_text("custom")
        self.main("del", "filemanager")
        self.assertEqual(old.read_text(), "custom")

    def test_bfm_rollback(self):
        old = self.tiles / "BananaFileManager.sh"
        folder = self.data / "store/apps/bananafilemanager"
        script = f"#!/bin/sh\nexport BFM_DIR={folder}\nexec python3 {folder}/menu.py\n"
        folder.mkdir(parents=True)
        (folder / "BananaFileManager.py").touch()
        old.write_text(script)
        self.xml.write_text("<broken>")
        with self.assertRaises(subprocess.CalledProcessError):
            self.main("add", "filemanager")
        self.assertEqual(old.read_text(), script)
        self.assertTrue((folder / "BananaFileManager.py").is_file())
        self.assertFalse((self.tiles / "CananaFileManager.sh").exists())

    def test_manager_stop(self):
        self.main("add", "filemanager")
        folder = self.g["CFM"]
        (folder / "data").mkdir()
        pidfile = folder / "data/CananaFileManager.pid"
        pidfile.write_text("99999")
        (folder / "CananaFileManager.pid").write_text("99998")
        original = self.g["read"]
        cmd = [b"python3\0" + os.fsencode(folder / "CananaFileManager.py") + b"\0--daemon\0", b""]
        def read(p):
            if str(p) == "/proc/99999/cmdline":
                return cmd.pop(0)
            if str(p) == "/proc/99998/cmdline":
                return b"python3\0unrelated.py\0"
            return original(p)
        with patch.dict(self.g, read=read), patch("os.kill") as kill:
            self.main("del", "filemanager")
            kill.assert_called_once_with(99999, self.g["signal"].SIGTERM)
        self.assertFalse(pidfile.exists())

    def test_cn_catalog_upgrade(self):
        cache = self.data / "store/data/catalog.json"
        cache.parent.mkdir(parents=True)
        cache.write_text('{"apps":[{"id":"bananafilemanager"}]}')
        packaged = self.share / "apps/store/catalog.json"
        packaged.parent.mkdir(parents=True)
        packaged.write_text('{"apps":[{"id":"cananafilemanager"}]}')
        self.main("migrate-catalog")
        self.assertIn("cananafilemanager", cache.read_text())
        self.assertNotIn("bananafilemanager", cache.read_text())
        fresh = '{"apps":[{"id":"cananafilemanager"},{"id":"new"}]}'
        cache.write_text(fresh)
        self.main("migrate-catalog")
        self.assertEqual(cache.read_text(), fresh)

    def test_cfm_dual_screen_upgrade(self):
        cfm = self.g["CFM"]
        tile = self.tiles / "CananaFileManager.sh"
        tile.write_bytes(self.g["old_file_tile"]())
        (cfm / "cert").mkdir(parents=True)
        (cfm / "cert/cert.pem").write_text("private")
        (cfm / "VERSION").write_text("1.0.10")
        (cfm / "menu.py").write_text("single")
        self.main("add", "filemanager")
        self.assertEqual((cfm / "menu.py").read_text(), "bundled")
        self.assertIn("launch.sh", tile.read_text())
        self.assertTrue((cfm / "launch.sh").is_file())
        self.assertEqual((cfm / "cert/cert.pem").read_text(), "private")

    def test_missing_payload(self):
        old = self.tiles / "FileManager.sh"
        old.write_bytes(self.g["LEGACY_FILE"])
        (self.share / "filemanager/menu.py").unlink()
        (self.usr / "bin/syncthing").unlink()
        for app in ("filemanager", "syncthing"):
            with self.assertRaises(FileNotFoundError):
                self.main("add", app)
        self.assertTrue(old.exists())
        self.assertFalse((self.tiles / "Syncthing.sh").exists())

    def test_legacy_rollback_and_retry(self):
        old = self.tiles / "FileManager.sh"
        old.write_bytes(self.g["LEGACY_FILE"])
        # Fail after the new files and launcher have already been written.
        self.xml.write_text("<gameList>")
        with self.assertRaises(subprocess.CalledProcessError):
            self.main("add", "filemanager")
        self.assertEqual(old.read_bytes(), self.g["LEGACY_FILE"])
        self.assertFalse((self.tiles / "CananaFileManager.sh").exists())
        self.assertFalse((self.g["CFM"] / "VERSION").exists())
        self.xml.write_text("<gameList><game><path>./FileManager.sh</path></game></gameList>")
        self.main("add", "filemanager")
        self.assertFalse(old.exists())
        self.assertEqual([p.text for p in ET.parse(self.xml).findall("game/path")], ["./CananaFileManager.sh"])

    def test_preserve_user_core(self):
        core = self.data / "retroarch/cores/onsyuri_libretro.so"
        core.parent.mkdir(parents=True)
        core.write_bytes(b"core")
        settings = self.conf / "settings.conf"
        settings.write_text("core.ons = onsyuri\n")
        self.main("add", "onscripter")
        self.main("del", "onscripter")
        self.assertEqual(core.read_bytes(), b"core")
        self.assertEqual(settings.read_text(), "core.ons = onsyuri\n")

    def test_bezel_relaunch(self):
        from unittest.mock import MagicMock
        self.main("add", "bezelswitch")
        tile = self.tiles / "BezelSwitch.sh"
        original = self.xml.read_bytes()
        # Run real startup and apply twice, replacing just the display/input layer.
        source = LIB.parents[1] / "share/banana/bezelswitch/app.py"
        app = self.share / "bezelswitch/app.py"
        app.parent.mkdir()
        app.write_text(source.read_text().replace('"/data/', f'"{self.data}/'))
        with patch("ctypes.CDLL"), patch.dict(os.environ):
            g = runpy.run_path(str(app))["main"].__globals__
        self.addCleanup(g["_logf"].close)
        g.update(init_sdl=lambda: (None,) * 4, Assets=MagicMock(), Fonts=MagicMock(),
                 BEVELS=str(source.parent / "bevels"))
        real_app = g["App"]
        for index in (0, 7):
            instance = MagicMock(sel=index)
            instance.run.side_effect = lambda: real_app.apply(instance)
            g["App"] = MagicMock(return_value=instance)
            g["main"]()
            self.assertEqual(instance.state, "success")
            self.assertTrue(os.access(tile, os.X_OK))
            self.assertEqual(self.xml.read_bytes(), original)
            for name in ("top.png", "bottom.png"):
                self.assertEqual((Path(g["TARGET_DIR"]) / name).read_bytes(),
                                 (Path(g["BEVELS"]) / f"bevel_{index}.png").read_bytes())

    def test_bezel_repair(self):
        lib = self.g["LIB"]
        helper = lib / "cn-gamelist-sync"
        helper.write_text(helper.read_text().replace("/usr/libexec/banana/", str(lib) + "/"))
        (lib / "board").write_text("#!/bin/sh\necho rgds-plus\n")
        (lib / "board").chmod(0o755)
        (lib / "cn-app").write_text((LIB / "cn-app").read_text().replace('Path("/data")', f'Path("{self.data}")').replace('Path("/usr")', f'Path("{self.usr}")'))
        (lib / "cn-app").chmod(0o755)
        legacy = self.tiles / "GBAds遮罩切换.sh"
        legacy.write_text("standalone")
        tile = self.tiles / "BezelSwitch.sh"
        self.xml.write_text("<gameList><game><path>./GBAds遮罩切换.sh</path><image>./images/bezelswitch-cover.png</image></game></gameList>")
        boot = [helper, "add", "CNApps.sh", "manager", "CNApps.png"]
        subprocess.run(boot, check=True)
        self.assertFalse(tile.exists())
        legacy.unlink()
        subprocess.run(boot, check=True)
        self.assertEqual(tile.read_bytes(), self.g["launcher"]("bezelswitch"))
        self.assertNotIn(legacy.name, self.xml.read_text())
        self.main("del", "bezelswitch")
        subprocess.run(boot, check=True)
        self.assertFalse(tile.exists())

    def media_fixture(self, app):
        src = self.share / "media" / app
        for rel in ("bin/" + app, "launch.sh", "assets/icon-256.png", "lib/mpv/libmpv.so.2"):
            path = src / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("client")
        (src / "VERSION").write_text("1.0")
        return src

    def test_media_install_and_remove(self):
        for app, (name, _) in self.g["MEDIA"].items():
            with self.subTest(app=app):
                src = self.share / "media" / app
                if os.getenv("MEDIA_FIXTURE"):
                    src.parent.mkdir(exist_ok=True)
                    src.symlink_to(Path(os.environ["MEDIA_FIXTURE"]) / app)
                else:
                    self.media_fixture(app)
                root = self.data / "store/apps" / app
                tile = self.tiles / (name + ".sh")
                self.main("add", app)
                self.assertEqual(self.g["media_state"](app), "managed")
                self.assertTrue(os.access(root / "bin" / app, os.X_OK))
                self.assertTrue(os.access(root / "launch.sh", os.X_OK))
                self.assertEqual((root / "VERSION").read_bytes(), (src / "VERSION").read_bytes())
                self.assertIn(str(root / "launch.sh"), tile.read_text())
                for folder in ("data", "config", "cache"):
                    (root / folder).mkdir(exist_ok=True)
                    (root / folder / "user").write_text("keep")
                (root / "bin" / app).unlink()
                self.main("add", app)
                self.assertTrue((root / "bin" / app).is_file())
                self.assertEqual(len(ET.parse(self.xml).findall("game")), 1)
                self.main("del", app)
                self.assertIsNone(self.g["media_state"](app))
                self.assertFalse(tile.exists())
                self.assertFalse((root / "bin").exists())
                for folder in ("data", "config", "cache"):
                    self.assertEqual((root / folder / "user").read_text(), "keep")

    def test_media_external_and_rollback(self):
        app = "qmunana"
        src = self.media_fixture(app)
        (src / "bin" / app).write_text("old")
        self.main("add", app)
        root = self.data / "store/apps" / app
        (src / "bin" / app).write_text("new")
        (src / "VERSION").write_text("2.0")
        self.xml.write_text("<gameList>")
        with self.assertRaises(subprocess.CalledProcessError):
            self.main("add", app)
        self.assertEqual((root / "bin" / app).read_text(), "old")
        self.assertEqual(self.g["media_state"](app), "managed")
        (root / "VERSION").write_text("3.0")
        self.assertEqual(self.g["media_state"](app), "external")
        self.main("add", app)
        self.main("del", app)
        self.assertEqual((root / "VERSION").read_text(), "3.0")
        self.assertTrue((self.tiles / "Qmunana.sh").exists())

    def test_media_broken_card_entry(self):
        path = self.data / "store/apps/bilinana"
        path.parent.mkdir(parents=True)
        path.write_text("unrelated file")
        with patch("builtins.print") as output:
            self.main("status")
        output.assert_any_call("bilinana", "external")
        self.main("del", "bilinana")
        self.assertEqual(path.read_text(), "unrelated file")
        self.media_fixture("qmunana")
        self.main("add", "qmunana")

    def test_media_space_and_retry(self):
        for app in self.g["MEDIA"]:
            src = self.media_fixture(app)
            root = self.data / "store/apps" / app
            with patch("shutil.copyfile", side_effect=OSError(28, "full")):
                with self.assertRaises(OSError):
                    self.main("add", app)
            self.assertIsNone(self.g["media_state"](app))
            self.main("add", app)
            with patch("shutil.copyfile", side_effect=OSError(28, "full")):
                self.main("add", app)  # unchanged installation needs no second copy
                (src / "bin" / app).write_text("update")
                with self.assertRaises(OSError):
                    self.main("add", app)
            self.assertEqual((root / "bin" / app).read_text(), "client")
            self.main("add", app)
            self.assertEqual((root / "bin" / app).read_text(), "update")

    def test_media_missing_library(self):
        src = self.media_fixture("bilinana")
        (src / "lib/mpv/libmpv.so.2").unlink()
        with self.assertRaises(ValueError):
            self.main("add", "bilinana")
        self.assertFalse((self.tiles / "Bilinana.sh").exists())

    def test_board(self):
        board = self.conf / "board"
        model = self.conf / "model"
        cmdline = self.conf / "cmdline"
        cmdline.write_text("")
        for config, device, expected in (("rgds", "", "rgds"), ("rgds-plus", "", "rgds-plus"),
                                         ("universal", "Anbernic RG DS Plus", "rgds-plus"),
                                         ("universal", "Anbernic RG DS", "rgds"), ("", "", "")):
            board.write_text(config)
            model.write_text(device)
            result = subprocess.check_output(["sh", LIB / "board", board, model, cmdline], env={"PATH": os.environ["PATH"]})
            self.assertEqual(result.decode().strip(), expected)

    def pc_fixture(self):
        import shutil
        src = self.share / "pc98"
        if os.getenv("PC98_FIXTURE"):
            shutil.copytree(os.environ["PC98_FIXTURE"], src)
        else:
            (src / "bin").mkdir(parents=True)
            for name in ("launch.sh", "bin/kairo98", "kairo98-font.bmp", "kairo98.conf"):
                (src / name).write_bytes(b"default")
            (src / "VERSION").write_text("1.0.2")
            (src / "merge-systems.py").write_text(
                'DEFAULT_RUN = "launcher"\n'
                'def merge(lines, mode, path):\n'
                '    block = ["[pc98]\\n", "run = launcher\\n"]\n'
                '    if mode == "--remove": return [] if lines == block else lines\n'
                '    return lines or block\n')
        return self.data / "store/apps/bananos-pc98"

    def test_pc98_lifecycle(self):
        app = self.pc_fixture()
        config = self.conf / "systems.conf"
        for _ in range(2):
            self.main("add", "pc98")
            self.assertEqual(config.read_text().count("[pc98]"), 1)
            self.assertTrue(os.access(app / "bin/kairo98", os.X_OK))
            self.assertTrue(os.access(app / "launch.sh", os.X_OK))
            self.assertEqual(len(ET.parse(self.xml).findall("game")), 1)
        (app / "states").mkdir()
        (app / "states/save").write_bytes(b"save")
        (app / "kairo98.conf").write_text("personal")
        self.main("del", "pc98")
        self.assertFalse((app / "bin/kairo98").exists())
        self.assertNotIn("[pc98]", config.read_text())
        self.main("add", "pc98")
        self.assertEqual((app / "states/save").read_bytes(), b"save")
        self.assertEqual((app / "kairo98.conf").read_text(), "personal")

    def test_pc98_external_and_rollback(self):
        app = self.pc_fixture()
        config = self.conf / "systems.conf"
        config.write_text("[pc98]\nrun = custom\n")
        self.xml.write_text("<broken>")
        with self.assertRaises(subprocess.CalledProcessError):
            self.main("add", "pc98")
        self.assertFalse((app / "launch.sh").exists())
        self.xml.unlink()
        self.main("add", "pc98")
        self.main("del", "pc98")
        self.assertEqual(config.read_text(), "[pc98]\nrun = custom\n")
        (app / "VERSION").write_text("2.0")
        self.assertEqual(self.g["pc_state"](), "external")
        for action in ("add", "del"):
            with self.assertRaises(ValueError):
                self.main(action, "pc98")

    def test_full(self):
        with patch.object(os, "fsync", side_effect=OSError(28, "full")):
            for action, app in (("done", None), ("add", "netboost"), ("add", "onscripter")):
                with self.assertRaises(OSError):
                    self.main(action, app)
        self.assertFalse((self.conf / ".cn-apps-rev").exists())
        self.assertFalse(list(self.tiles.iterdir()))
        old = self.conf / "systems.conf"
        old.write_text("[gba]\n")
        with patch.object(os, "fsync", side_effect=[None, None, OSError(28, "full")]):
            with self.assertRaises(OSError):
                self.main("add", "onscripter")
        self.assertEqual(old.read_text(), "[gba]\n")
        self.assertFalse(list((self.data / "retroarch/cores").glob("*")))


if __name__ == "__main__":
    unittest.main()
