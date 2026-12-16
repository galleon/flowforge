"""A small Odoo client (XML-RPC, standard library) for the coworker-assistant tools."""
import os
import threading
import xmlrpc.client


class OdooError(Exception):
    pass


class Odoo:
    def __init__(self):
        self.url = os.environ["ODOO_URL"].rstrip("/")
        self.public = (os.getenv("ODOO_PUBLIC_URL") or self.url).rstrip("/")
        self.db, self.login, self.password = os.environ["ODOO_DB"], os.getenv("ODOO_USER", "admin"), os.environ["ODOO_PASSWORD"]
        self._uid = None
        self._local = threading.local()  # (ServerProxy is not thread-safe; handlers run in a thread pool)

    @property
    def models(self):
        if not hasattr(self._local, "models"):
            self._local.models = xmlrpc.client.ServerProxy(f"{self.url}/xmlrpc/2/object", allow_none=True)
        return self._local.models

    @property
    def uid(self) -> int:
        if self._uid is None:
            uid = xmlrpc.client.ServerProxy(f"{self.url}/xmlrpc/2/common").authenticate(self.db, self.login, self.password, {})
            if not uid:
                raise OdooError(f"cannot log in to Odoo database {self.db!r} as {self.login!r}")
            self._uid = uid
        return self._uid

    def call(self, model: str, method: str, *args, **kw):
        try:
            return self.models.execute_kw(self.db, self.uid, self.password, model, method, list(args), kw)
        except xmlrpc.client.Fault as e:
            if "cannot marshal None" in e.faultString:  # done; it returned nothing, which XML-RPC cannot say
                return None
            raise OdooError(e.faultString.strip().splitlines()[-1]) from None
        except OSError as e:
            raise OdooError(f"Odoo is not reachable at {self.url}: {e}") from None

    def read(self, model: str, ids: list[int], fields: list[str]) -> list[dict]:
        return self.call(model, "read", ids, fields=fields) if ids else []

    def link(self, model: str, rid: int) -> str:
        return f"{self.public}/odoo/{model}/{rid}"

    def note(self, model: str, rid: int, text: str) -> None:
        """An internal note in the record's chatter (plain text: Odoo escapes HTML sent over XML-RPC)."""
        self.call(model, "message_post", [rid], body=text, message_type="comment", subtype_xmlid="mail.mt_note")
