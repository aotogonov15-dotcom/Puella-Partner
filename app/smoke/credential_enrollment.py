"""取得済み値から未認可scopeを組み立てる純粋な準備処理。IO・登録・pin設定はしない。

実credentialを渡す操作は別途承認・review済みの取得経路を必要とする。
このmoduleはgetter、CLI、issuer、永続化、cleanup ownerを追加しない。
"""

from dataclasses import asdict, fields
from hashlib import sha256

from app.smoke.live_admission import CredentialSelection
from app.smoke.offline_identity_pin import OfflineIdentityPin
from app.smoke.responses_transport import ResponsesTransportError, TransportFailure
from app.smoke.scoped_activation import ScopedTrialConditions


def prepare_credential_scope(pin, record, selection, value):
    """Return a complete *proposal*, never install or publish it.

    record supplies every existing scope field except credential_sha256. There
    are no defaults and an existing digest cannot be overwritten. selection is
    the independently selected source metadata; value stays in caller memory.
    Tests use synthetic values only. No callback or credential source is invoked.
    """
    try:
        if (type(pin) is not OfflineIdentityPin
                or type(record) is not dict
                or set(record) != {f.name for f in fields(ScopedTrialConditions)} - {"credential_sha256"}
                or type(selection) is not CredentialSelection
                or type(record["credentials"]) is not dict
                or record["credentials"] != asdict(selection)
                or type(value) is not str or not value):
            raise ValueError()
        pin.__post_init__()
        selection.__post_init__()
        scope = ScopedTrialConditions.from_record({
            **record, "credential_sha256": sha256(value.encode("utf-8")).hexdigest(),
        })
        pin.validate_scope(scope)
        return scope
    except BaseException:
        # Do not expose source values, identity, codec errors or display chains.
        # Failure/interruption publishes nothing and never repairs/retries.
        raise ResponsesTransportError(TransportFailure.NOT_AUTHORIZED) from None
