"""native資源のrelease receipt。数値handleの再利用からclose責任を分離する。"""
import ctypes
import threading

from app.smoke.paths import IsolationError

_current = threading.local()


class CleanupPending(IsolationError):
    def __init__(self, operation, errors):
        super().__init__(operation)
        self.errors = tuple(errors)


def _value(value):
    return getattr(value, "value", value)


def capture_release(kernel, name="CloseHandle"):
    """ctypesの生BOOLをwrapperのreturnより前に同じoperationへ記録する。"""
    function = getattr(kernel, name)
    if not isinstance(function, ctypes._CFuncPtr):
        return  # 未観測wrapperの例外はUNKNOWN。成功を推測しない。
    if getattr(function, "_release_capture", False):
        return
    def receipt(result, _function, args):
        operation = getattr(_current, "operation", None)
        if operation is not None and operation.name == name and operation.value == _value(args[0]):
            operation._record(result)
        return result
    function.errcheck = receipt
    function._release_capture = True


class Release:
    """一つのslotに固定したclose/free。UNKNOWNは盲目的に再呼出ししない。"""
    def __init__(self, value, name="CloseHandle"):
        self.value = _value(value)
        self.name = name
        self.state = "not_attempted"
        self.error = None

    def _record(self, result):
        success = not result if self.name == "LocalFree" else bool(result)
        self.state = "succeeded" if success else "failed"
        self.error = None if success else ctypes.get_last_error()

    def run(self, function):
        if self.state == "succeeded":
            return
        if self.state == "unknown":
            raise IsolationError("diagnostic release result unknown; exact receipt required")
        self.state = "unknown"  # entry前に責任保持。例外だけでは再closeしない。
        previous = getattr(_current, "operation", None)
        _current.operation = self
        try:
            result = function(self.value)
            if self.state == "unknown":
                self._record(result)
            if self.state != "succeeded":
                raise IsolationError("diagnostic release BOOL failure; cleanup pending")
        finally:
            _current.operation = previous


def release_slot(operations, key, resource, attribute, function, name="CloseHandle"):
    """成功receiptとslot更新を別々に再駆動可能にする。slotごとに一回だけ。"""
    value = _value(getattr(resource, attribute))
    operation = operations.get(key)
    if operation is None:
        if not value:
            return
        operation = operations[key] = Release(value, name)
    if value not in (None, operation.value):
        raise IsolationError("diagnostic release slot identity conflict")
    if value is None and operation.state != "succeeded":
        raise IsolationError("diagnostic release slot cleared without receipt")
    operation.run(function)
    setattr(resource, attribute, None)


def release_many(actions):
    """一resourceの失敗中も他の独立releaseを進める。例外はbody-free。"""
    errors = []
    for action in actions:
        try:
            action()
        except Exception as error:
            errors.append(error)
    if len(errors) == 1:
        raise errors[0]  # 既存呼出側の例外型・identityを維持する。
    if errors:
        raise CleanupPending("diagnostic release pending", errors)


class Stop:
    """停止結果は帰還証拠ではない。明確な失敗・不明は同じ有効handleで再駆動。"""
    def __init__(self):
        self.state = "not_attempted"

    def run(self, function, handle):
        if self.state == "succeeded":
            return
        self.state = "unknown"
        result = function(handle, 124)
        self.state = "succeeded" if result else "failed"
        if not result:
            raise IsolationError("diagnostic stop BOOL failure; return pending")
