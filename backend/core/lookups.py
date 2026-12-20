"""`field__any=[...]`: matches rows whose value is in the list, as `field = ANY(%s)` with the
whole list bound as ONE Postgres array.

`field__in=[...]` renders one placeholder per element. Today that is harmless (Django's
psycopg 3 backend binds client-side by default, so no bind parameters reach Postgres), but
with `server_side_binding` on it becomes one bind per element: the wire protocol counts a
statement's binds in 16 bits, so a large enough list fails, and every list length is a new
statement that never reuses a plan. `__any` stays one parameter and one statement shape
whatever the size - the parity of backend_java's native `id = any(cast(:ids as varchar[]))`
(PR #707).

The list is passed through as-is (no per-element `get_prep_value`), so use it for plain
values such as ids, not for values that need field conversion. Registered in
CoreConfig.ready.
"""

from django.db.models import Field, Lookup


class AnyLookup(Lookup):
    lookup_name = "any"
    # The right-hand side is a list for the array, not one value of the field's type - running
    # it through e.g. CharField.get_prep_value would turn it into the string "['a', 'b']".
    prepare_rhs = False

    def as_sql(self, compiler, connection):
        lhs, lhs_params = self.process_lhs(compiler, connection)
        rhs, rhs_params = self.process_rhs(compiler, connection)
        return f"{lhs} = ANY({rhs})", [*lhs_params, *rhs_params]


Field.register_lookup(AnyLookup)
