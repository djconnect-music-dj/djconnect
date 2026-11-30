"""Opaque Widget consent epochs for the exact owning ordinary pair."""

from dataclasses import dataclass
import hashlib

from .direct_rich_wire import HASH, canonical
from .surface_push_contract import SurfacePushError, require

CONTRACT_HEADER = "X-DJConnect-Widget-Consent-Contract"
EPOCH_CHANGED = "native_widget_consent_epoch_changed"
EPOCH_REQUIRED = "native_widget_consent_epoch_required"
REVOKED = "native_widget_registration_revoked"


class WidgetEpochRetired(SurfacePushError):
    """Authentication already established an unambiguous original tombstone."""

    def __init__(self, epoch):
        super().__init__(REVOKED, 409)
        self.epoch = epoch


def contract_version(headers):
    values = headers.getall(CONTRACT_HEADER, [])
    require(values in ([], ["1"], ["2"]), "invalid_request")
    return 2 if values == ["2"] else 1


def require_epoch(value):
    require(type(value) is str and HASH.fullmatch(value) is not None, "invalid_request")


def epoch_ref(ordinary_binding, native_binding, instance_id, generation, state):
    return hashlib.sha256(b"DJC-WIDGET-CONSENT-EPOCH-V2\n" + canonical([
        ordinary_binding, native_binding, instance_id, generation, state,
    ])).hexdigest()


def recorded_epoch(pair, ordinary_binding):
    return epoch_ref(ordinary_binding, pair.registration.binding, pair.acknowledgement.instance_id,
                     pair.acknowledgement.auth_generation, "recorded")


@dataclass(frozen=True)
class Adoption:
    native_binding: str
    operation_id: str
    predecessor_epoch: str


def adoption(tx, ordinary_binding):
    row = tx.fetchone("SELECT native_binding,operation_id,predecessor_epoch "
                      "FROM djconnect_native_widget_v2 WHERE ordinary_binding=?", (ordinary_binding,))
    return Adoption(*row) if row is not None else None


def adopt(tx, ordinary_binding, native_binding, operation_id, predecessor_epoch=""):
    tx.execute("INSERT INTO djconnect_native_widget_v2 VALUES (?,?,?,?) "
               "ON CONFLICT(ordinary_binding) DO UPDATE SET native_binding=excluded.native_binding,"
               "operation_id=excluded.operation_id,predecessor_epoch=excluded.predecessor_epoch",
               (ordinary_binding, native_binding, operation_id, predecessor_epoch))
