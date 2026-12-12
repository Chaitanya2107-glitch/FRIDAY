"""Small, owned native windows for lab entry and simulation playback."""

import json
import os
from pathlib import Path
import subprocess
import sys
import threading

ROOT = Path(__file__).resolve().parents[1]


class StudyWindows:
    def __init__(self):
        self._children = {}
        self._lock = threading.Lock()
        self._closed = False

    @staticmethod
    def _stop(child):
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(1)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()

    def open(self, mode, payload):
        with self._lock:
            if self._closed:
                raise ValueError('Study tools are shutting down.')
            if (current := self._children.get(mode)) is not None and current.poll() is None:
                if mode == 'lab':
                    raise ValueError('Close the existing Lab window before opening another one.')
                self._stop(current)
            executable = Path(sys.executable)
            env = os.environ.copy()
            if os.name == 'nt':
                env['__PYVENV_LAUNCHER__'] = str(executable.with_name('python.exe'))
                executable = Path(getattr(sys, '_base_executable', sys.executable)).with_name('python.exe')
            child = subprocess.Popen([str(executable), '-B', '-m', 'interfaces.study_window', mode], cwd=ROOT,
                                     stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     text=True, encoding='utf-8', env=env,
                                     creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
            try:
                with child.stdin:
                    json.dump(payload, child.stdin, ensure_ascii=True, allow_nan=False)
            except (OSError, TypeError, ValueError):
                self._stop(child)
                raise
            self._children[mode] = child

    def reap(self):
        with self._lock:
            self._children = {mode: child for mode, child in self._children.items() if child.poll() is None}

    def close(self):
        with self._lock:
            self._closed = True
            for child in self._children.values():
                self._stop(child)
            self._children.clear()


def _lab(root, readings):
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    from tkinter.scrolledtext import ScrolledText
    from services.study import lab

    root.title('FRIDAY Lab')
    root.minsize(540, 460)
    panel = ttk.Frame(root, padding=14)
    panel.pack(fill='both', expand=True)
    ttk.Label(panel, text='Paste readings as CSV, tab-separated values or spaces.\n'
                          'Use one y column, x y pairs, or a header such as x,y,ux,uy.').pack(anchor='w')
    data = ScrolledText(panel, width=68, height=10, wrap='none')
    data.pack(fill='both', expand=True, pady=(8, 10))
    data.insert('1.0', readings)
    fields = ttk.Frame(panel)
    fields.pack(fill='x')
    values = {}
    for row, (name, label) in enumerate((('instrument_x', 'Shared x uncertainty'), ('instrument_y', 'Shared y uncertainty'),
                                        ('formula', 'Optional formula (e.g. y/x)'))):
        ttk.Label(fields, text=label).grid(row=row, column=0, sticky='w', padx=(0, 10), pady=2)
        values[name] = tk.StringVar()
        ttk.Entry(fields, textvariable=values[name]).grid(row=row, column=1, sticky='ew')
    fields.columnconfigure(1, weight=1)
    buttons = ttk.Frame(panel)
    buttons.pack(fill='x', pady=8)
    output = tk.StringVar(value='Analyze readings or choose a folder to save the report and graph.')
    ttk.Label(panel, textvariable=output, wraplength=500, justify='left').pack(anchor='w')

    def run(save=False):
        try:
            report = lab.analyze(data.get('1.0', 'end-1c'), **{key: value.get() for key, value in values.items()})
            output.set(lab.calculations(report))
            if save and (selected := filedialog.askdirectory(parent=root, title='Choose where to save the Lab folder', mustexist=True)):
                path = lab.save(report, selected)
                output.set(lab.calculations(report) + f'\nSaved in {path}')
        except (ValueError, ArithmeticError, SyntaxError, OSError) as error:
            messagebox.showerror('Lab readings', str(error), parent=root)
        except ImportError:
            messagebox.showerror('Lab graph', 'Install the project requirements to save a graph.', parent=root)

    ttk.Button(buttons, text='Analyze', command=run).pack(side='left')
    ttk.Button(buttons, text='Choose folder and save', command=lambda: run(save=True)).pack(side='left', padx=8)
    data.focus_set()


def _simulation(root, payload):
    import math
    import time
    import tkinter as tk
    from tkinter import ttk
    from services.study.simulations import Simulation

    model = Simulation(**payload)
    root.title('FRIDAY · ' + model.title)
    root.resizable(False, False)
    panel = ttk.Frame(root, padding=12)
    panel.pack()
    ttk.Label(panel, text=model.title, font=('TkDefaultFont', 14, 'bold')).pack(anchor='w')
    ttk.Label(panel, text=model.description(), justify='left').pack(anchor='w', pady=(4, 8))
    canvas = tk.Canvas(panel, width=460, height=270, bg='#102034', highlightthickness=0)
    canvas.pack()
    trace = [model.point(model.duration * i / 120) for i in range(121)]
    anchors = trace + [(0., 0.)]
    left, right = min(x for x, _ in anchors), max(x for x, _ in anchors)
    lower, upper = min(y for _, y in anchors), max(y for _, y in anchors)
    scales = (400 / (right-left) if right > left else math.inf, 216 / (upper-lower) if upper > lower else math.inf)
    sx, sy = (scales if model.kind in {'rc', 'projectile'} else (min(scales),) * 2)
    sx, sy = (value if math.isfinite(value) else 1. for value in (sx, sy))

    def screen(point):
        x, y = point
        return 230 + (x - (left+right)/2) * sx, 135 + ((upper+lower)/2 - y) * sy

    canvas.create_line(*(coord for point in trace for coord in screen(point)), fill='#5393b3', width=2)
    ox, oy = screen((0., 0.))
    if model.kind == 'orbit':
        canvas.create_oval(ox-11, oy-11, ox+11, oy+11, fill='#74bbde', outline='')
    rod = canvas.create_line(ox, oy, ox, oy, fill='#d4e7f0', width=2) if model.kind == 'pendulum' else None
    dot = canvas.create_oval(0, 0, 0, 0, fill='#ffc77c', outline='')
    playback = min(10., max(2., model.duration)) if model.kind != 'orbit' else 8.
    ttk.Label(panel, text='Playback time is scaled to fit the demonstration.' if playback != model.duration else 'Real-time playback.').pack(anchor='w', pady=(6, 0))
    started = time.monotonic()
    callback = None

    def frame():
        nonlocal callback
        phase = (time.monotonic() - started) % (playback + (.5 if model.kind in {'projectile', 'rc'} else 0))
        x, y = screen(model.point(model.duration * min(1, phase / playback)))
        canvas.coords(dot, x-5, y-5, x+5, y+5)
        if rod is not None:
            canvas.coords(rod, ox, oy, x, y)
        callback = root.after(80, frame)

    def close():
        if callback is not None:
            root.after_cancel(callback)
        root.destroy()

    ttk.Button(panel, text='Close', command=close).pack(anchor='e', pady=(6, 0))
    root.protocol('WM_DELETE_WINDOW', close)
    root.bind('<Escape>', lambda _: close())
    frame()


def main():
    import tkinter as tk
    from services.source_guard import install

    install()
    mode, = sys.argv[1:]
    payload = json.loads(sys.stdin.read(210000))
    root = tk.Tk()
    if mode == 'lab':
        _lab(root, payload['readings'])
    elif mode == 'simulation':
        _simulation(root, payload)
    elif mode == 'ocr':
        from interfaces.ocr_window import own_processes, show

        job = own_processes()
        try:
            show(root)
            root.mainloop()
        finally:
            if job is not None:
                job.Close()
        return
    else:
        root.destroy()
        return
    root.mainloop()


if __name__ == '__main__':
    main()
