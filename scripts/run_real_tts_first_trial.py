"""Operator-only coordinator entry. No CLI/env flag authorizes real TTS."""
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    if len(sys.argv) != 2:
        print('{"status":"RECIPE_REQUIRED_NO_EXECUTION"}')
        return 2
    from app.smoke.tts_first_trial_coordinator import NativeBindings, coordinate
    try:
        with Path(sys.argv[1]).open('rb') as stream:
            data = stream.read(16*1024*1024+1)
        if len(data) > 16*1024*1024:
            raise ValueError()
        recipe = json.loads(data)
        with os.fdopen(os.dup(1), 'w', encoding='utf-8', buffering=1) as console:
            def publish(phase):
                console.write(json.dumps(dict(phase=phase))+'\n')
            def confirm(stage):
                publish(stage)
                # Human availability/control only, never source authority.
                return sys.stdin.readline().strip() == 'CONFIRM'
            result = coordinate(recipe, NativeBindings(confirm, publish))
            console.write(json.dumps(result)+'\n')
        return 0 if result['status'] == 'SUCCEEDED' else 1
    except BaseException:
        print('{"status":"STOPPED"}')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
