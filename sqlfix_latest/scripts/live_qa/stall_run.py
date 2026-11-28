"""Runs phase3_worker.py and, at DUMP_AT seconds, writes every thread's stack and every asyncio task's stack to stall_dump.txt."""
import asyncio, faulthandler, io, os, runpy, sys, threading, time
DUMP_AT = float(os.environ.get("DUMP_AT", "110"))
out = open("/projects/sandbox/qa/stall_dump.txt", "w")
loop_ref = {}
_orig_run = asyncio.run
def run(coro, **kw):
    async def wrap():
        loop_ref["loop"] = asyncio.get_running_loop()
        return await coro
    return _orig_run(wrap(), **kw)
asyncio.run = run
def dump():
    time.sleep(DUMP_AT)
    out.write("=== THREAD STACKS ===\n"); out.flush()
    faulthandler.dump_traceback(file=out, all_threads=True); out.flush()
    loop = loop_ref.get("loop")
    if loop:
        def tasks():
            buf = io.StringIO()
            for t in asyncio.all_tasks(loop):
                buf.write(f"--- {t.get_name()} done={t.done()}\n")
                t.print_stack(limit=6, file=buf)
            out.write("=== ASYNCIO TASKS ===\n" + buf.getvalue()); out.flush()
        loop.call_soon_threadsafe(tasks)
        time.sleep(3)
        out.write("(task dump scheduled; if absent above, the event loop was blocked)\n"); out.flush()
threading.Thread(target=dump, daemon=True).start()
sys.argv = ["phase3_worker.py"] + sys.argv[1:]
runpy.run_path("/projects/sandbox/qa/phase3_worker.py", run_name="__main__")
