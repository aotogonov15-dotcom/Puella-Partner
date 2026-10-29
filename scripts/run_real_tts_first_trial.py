"""Operator-only coordinator entry. No CLI/env flag authorizes real TTS."""
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    if not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode):
        print('{"status":"ISOLATED_NO_SITE_NO_BYTECODE_REQUIRED"}')
        return 2
    saving = len(sys.argv) == 3 and sys.argv[1] == '--save-recipe'
    if len(sys.argv) != 2 and not saving:
        print('{"status":"FRESH_LAUNCH_DIRECTORY_REQUIRED_NO_EXECUTION"}')
        return 2
    from app.smoke.tts_first_trial_coordinator import launch, save_private_recipe
    from app.services.fresh_private_directory import _hold_unknown
    try:
        duplicate = os.dup(1)
        try:
            console = os.fdopen(duplicate, 'w', encoding='utf-8', buffering=1)
        except BaseException:
            _hold_unknown()
        try:
            def publish(phase):
                console.write(json.dumps(dict(phase=phase))+'\n')
            def confirm(stage):
                publish(stage)
                # Human availability/control only, never source authority.
                return sys.stdin.readline().strip() == 'CONFIRM'
            if saving:
                result = save_private_recipe(Path(sys.argv[2]),sys.stdin.buffer,permanent=True)
            else:
                result = launch(Path(sys.argv[1]), confirm, publish, permanent=True)
            console.write(json.dumps(result)+'\n')
        except BaseException:
            console.write('{"status":"STOPPED"}\n')
            return 1
        finally:
            try:
                console.close()
            except BaseException:
                _hold_unknown()
        return 0 if result['status'] in {'SUCCEEDED','RECIPE_SAVED','RUNTIME_INPUTS_CANDIDATE','RUNTIME_PARENT_LAYOUT_CANDIDATE'} else 1
    except BaseException:
        print('{"status":"STOPPED"}')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
