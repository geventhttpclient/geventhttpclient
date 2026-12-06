"""Pure ngh2: an idle client receives GOAWAY, or is dropped right after EOF."""
import gc
import sys

import ngh2

W = 16 * 1024 * 1024
mode = sys.argv[1]
for i in range(int(sys.argv[2])):
    c = ngh2.Connection(ngh2.Role.CLIENT)
    if mode in ("goaway", "goaway_window", "closed_window"):
        c.initiate_connection({ngh2.Setting.ENABLE_PUSH: 0, ngh2.Setting.MAX_HEADER_LIST_SIZE: 65536,
                               ngh2.Setting.INITIAL_WINDOW_SIZE: W})
        if mode != "goaway":
            c.set_local_window_size(W)
    else:
        c.initiate_connection()
    s = ngh2.Connection(ngh2.Role.SERVER)
    s.initiate_connection()
    s.receive_data(c.data_to_send())
    reply = s.data_to_send()
    s.events()
    if mode.startswith("goaway"):
        s.send_goaway(0, last_stream_id=0)
        reply += s.data_to_send()
    c.receive_data(reply)
    c.events()
    c.data_to_send()
    c.events()
    try:
        c.can_send_request
    except ngh2.NGH2Error:
        pass
    if i % 500 == 0:
        gc.collect()
print("ok", mode)
