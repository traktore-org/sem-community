"""(#1381) Test helper: a stand-in coordinator's ``start_user_now`` that
forwards to the stand-in's own ``set_plan_override`` mock — the same call the
real one makes, so a test can still assert on that single seam."""


def forward_start_user_now(coord):
    def _start(cid, minutes=None, *, fixed_end=False):
        if minutes is None:
            minutes = coord.now_minutes_for(cid)
        kw = {"user_now": True}
        if fixed_end:
            kw["fixed_end"] = True
        return coord.set_plan_override(cid, "force", minutes, **kw)
    coord.start_user_now = _start
    return coord
