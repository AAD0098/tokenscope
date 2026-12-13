"""Run one tokenscope command and report wall time and peak memory (Windows: PeakWorkingSetSize; POSIX: ru_maxrss).

    python scripts/bench_cli.py -- profile --home /path/to/home
Stdout of the command is discarded; the figures go to stderr as one line.
"""
import contextlib
import io
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))


def peak_mb():
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes

        class PMC(ctypes.Structure):
            _fields_ = [('cb', wintypes.DWORD), ('PageFaultCount', wintypes.DWORD)] + [
                (n, ctypes.c_size_t) for n in ('PeakWorkingSetSize', 'WorkingSetSize', 'QuotaPeakPagedPoolUsage',
                                               'QuotaPagedPoolUsage', 'QuotaPeakNonPagedPoolUsage',
                                               'QuotaNonPagedPoolUsage', 'PagefileUsage', 'PeakPagefileUsage')]
        k32, psapi = ctypes.windll.kernel32, ctypes.windll.psapi
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
        c = PMC()
        c.cb = ctypes.sizeof(c)
        psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(c), c.cb)
        return c.PeakWorkingSetSize / 1048576
    import resource
    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return r / (1048576 if sys.platform == 'darwin' else 1024)


def main():
    args = sys.argv[1:]
    if args and args[0] == '--':
        args = args[1:]
    from tokenscope import cli
    base = peak_mb()
    t = time.perf_counter()
    code = 0
    with contextlib.redirect_stdout(io.StringIO()):
        try:
            code = cli.main(args)
        except SystemExit as e:
            code = e.code
    dt = time.perf_counter() - t
    print(f'{" ".join(args)[:60]:60} exit={code} wall={dt:6.2f}s peak={peak_mb():7.1f}MB (import baseline {base:.1f}MB)',
          file=sys.stderr)


if __name__ == '__main__':
    main()
