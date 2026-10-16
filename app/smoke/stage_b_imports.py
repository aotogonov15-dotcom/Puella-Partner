"""real Stage B child専用の固定optional provider availability policy。"""

import importlib.util


def mask_openai_availability():
    """存在照会helperだけを限定。実importの探索・loader・auditは変更しない。

    OpenAIはこのchildでは利用不可なので、installed/absentのどちらもNone。
    import文とimport_moduleはutil.find_specを経由せず、既存のdenylistで拒否する。
    meta_path finderでNoneを返して後続finderへ許可する方法とは異なる。
    """
    original = importlib.util.find_spec

    def find_spec(name, package=None):
        if type(name) is str and name == "openai":
            return None
        return original(name, package)

    importlib.util.find_spec = find_spec
