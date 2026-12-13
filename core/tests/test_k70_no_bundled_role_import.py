"""K70（N13）：发布版不带白羽，Core 的任何模块都不能在导入时依赖 stella.roles.shiroha。"""
import subprocess
import sys
import textwrap


def test_core_imports_without_bundled_shiroha_package():
    script = textwrap.dedent(
        """
        import importlib, importlib.abc, pkgutil, sys

        class Block(importlib.abc.MetaPathFinder):
            def find_spec(self, name, path=None, target=None):
                if name == "stella.roles.shiroha" or name.startswith("stella.roles.shiroha."):
                    raise ImportError("blocked bundled role: " + name)
                return None

        sys.meta_path.insert(0, Block())
        import stella
        failed = []
        for info in pkgutil.walk_packages(stella.__path__, "stella."):
            if info.name.startswith("stella.roles.shiroha") or info.name.endswith("__main__"):
                continue
            try:
                importlib.import_module(info.name)
            except Exception as error:
                failed.append(info.name + ": " + type(error).__name__ + ": " + str(error))
        print(chr(10).join(failed))
        sys.exit(1 if failed else 0)
        """
    )
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=240)
    assert result.returncode == 0, result.stdout + result.stderr


def test_generator_without_voice_module_uses_neutral_state():
    from stella.proactive.generator import _PlainVoiceState

    state = _PlainVoiceState()
    assert (state.relationship_band, state.affect, state.memory_status, state.tension) == ("stranger", "neutral", "ready", "none")
