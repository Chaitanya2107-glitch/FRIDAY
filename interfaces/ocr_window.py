"""Select screen pixels, review the transcription and explicitly solve."""

import os
import threading
import tkinter as tk
from queue import Empty, SimpleQueue
from tkinter import ttk
from tkinter.scrolledtext import ScrolledText

from PIL import ImageGrab, ImageTk

from services import ocr
from services.failure_log import record


def own_processes():
    if os.name != 'nt':
        return None
    import win32api
    import win32job

    job = win32job.CreateJobObject(None, '')
    info_type = win32job.JobObjectExtendedLimitInformation
    info = win32job.QueryInformationJobObject(job, info_type)
    info['BasicLimitInformation']['LimitFlags'] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(job, info_type, info)
    win32job.AssignProcessToJobObject(job, win32api.GetCurrentProcess())
    return job


def screen():
    from services.vision.screen import _monitor_under_cursor

    return ImageGrab.grab(bbox=_monitor_under_cursor(), all_screens=True)


def show(root):
    root.title('FRIDAY · Solve from screen')
    root.minsize(540, 420)
    root.withdraw()
    panel = ttk.Frame(root, padding=12)
    panel.pack(fill='both', expand=True)
    root.bind('<Escape>', lambda _event: root.destroy())

    def clear():
        for child in panel.winfo_children():
            child.destroy()

    def editor(parent, value='', *, height=5, readonly=False):
        box = ScrolledText(parent, height=height, width=68, wrap='word')
        box.pack(fill='both', expand=True, pady=4)
        box.insert('1.0', value)
        if readonly:
            box.configure(state='disabled')
        return box

    def background(task, result, failure):
        queue = SimpleQueue()

        def work():
            try:
                queue.put((result, task()))
            except (ValueError, OSError, RuntimeError) as error:
                queue.put((failure, str(error)))

        def poll():
            try:
                callback, value = queue.get_nowait()
            except Empty:
                root.after(50, poll)
                return
            callback(value)

        threading.Thread(target=work, name='ocr-window', daemon=True).start()
        root.after(50, poll)

    def retake():
        root.withdraw()
        root.after(180, select)

    def review(draft, error=''):
        clear()
        ttk.Label(panel, text='I read:').pack(anchor='w')
        if draft.needs_typing:
            editor(panel, draft.text, height=3, readonly=True)
            ttk.Label(panel, text='The reading is uncertain. Retake the capture or type the problem.', wraplength=580).pack(anchor='w')
        else:
            ttk.Label(panel, text='Check each symbol and edit the text if needed.').pack(anchor='w')
        box = editor(panel, '' if draft.needs_typing else draft.text)
        box.focus_set()
        ttk.Label(panel, text=ocr.HANDWRITING, wraplength=580).pack(anchor='w')
        status = ttk.Label(panel, text=error, wraplength=580)
        status.pack(anchor='w')
        buttons = ttk.Frame(panel)
        buttons.pack(fill='x', pady=(8, 0))
        again = ttk.Button(buttons, text='Retake', command=retake)
        again.pack(side='left')

        def solve():
            submitted = box.get('1.0', 'end-1c')
            confirm_button.state(['disabled'])
            again.state(['disabled'])

            def rejected(message):
                status.configure(text=message)
                confirm_button.state(['!disabled'])
                again.state(['!disabled'])

            background(lambda: ocr.confirm(draft, confirmed=True, text=submitted), answer, rejected)

        confirm_button = ttk.Button(buttons, text='Confirm and solve', command=solve)
        confirm_button.pack(side='right')

    def answer(value):
        clear()
        if value.verification:
            label = {'verified': 'Verified', 'unverified': 'Unverified', 'failed': 'Verification failed'}
            ttk.Label(panel, text=label[value.verification.status], style='Heading.TLabel').pack(anchor='w')
        editor(panel, value.render(), height=16, readonly=True)
        ttk.Button(panel, text='Capture another problem', command=retake).pack(anchor='w')
        ttk.Button(panel, text='Close', command=root.destroy).pack(anchor='e')

    def select():
        clear()
        try:
            original = screen()
        except (OSError, ValueError):
            review(ocr.Draft('', 0), 'Screen capture is unavailable. Check screen access or type the problem.')
            root.deiconify()
            return
        preview = original.copy()
        preview.thumbnail((min(920, root.winfo_screenwidth() - 100), min(560, root.winfo_screenheight() - 240)))
        photo = ImageTk.PhotoImage(preview)
        ttk.Label(panel, text='Drag around the problem, then choose how to read it.').pack(anchor='w')
        canvas = tk.Canvas(panel, width=photo.width(), height=photo.height(), highlightthickness=0, cursor='crosshair')
        canvas.pack(pady=8)
        canvas.photo = photo
        canvas.create_image(0, 0, image=photo, anchor='nw')
        rectangle = canvas.create_rectangle(0, 0, 0, 0, outline='#1668d8', width=3)
        start = (0, 0)

        def begin(event):
            nonlocal start
            start = event.x, event.y
            drag(event)

        def drag(event):
            x, y = min(start[0], event.x), min(start[1], event.y)
            canvas.coords(rectangle, max(0, x), max(0, y), min(photo.width(), max(start[0], event.x)),
                          min(photo.height(), max(start[1], event.y)))

        canvas.bind('<ButtonPress-1>', begin)
        canvas.bind('<B1-Motion>', drag)
        canvas.bind('<ButtonRelease-1>', drag)
        status = ttk.Label(panel, text='')
        status.pack(anchor='w')

        def read(equations=False):
            x1, y1, x2, y2 = canvas.coords(rectangle)
            if x2 - x1 < 8 or y2 - y1 < 8:
                status.configure(text='Select a region around the problem first.')
                return
            sx, sy = original.width / photo.width(), original.height / photo.height()
            crop = original.crop((int(x1 * sx), int(y1 * sy), int(x2 * sx), int(y2 * sy)))
            clear()
            ttk.Label(panel, text='Reading the selection locally…', padding=8).pack(anchor='w')

            def rejected(message):
                record(None, 'ocr', 'screen image recognition', message)
                review(ocr.Draft('', 0), message)

            background(lambda: ocr.recognize(crop, equations=equations), review, rejected)

        buttons = ttk.Frame(panel)
        buttons.pack(fill='x')
        ttk.Button(buttons, text='Read selection', command=read).pack(side='left')
        ttk.Button(buttons, text='Equation OCR (optional)', command=lambda: read(True)).pack(side='left', padx=6)
        ttk.Button(buttons, text='Type problem', command=lambda: review(ocr.Draft('', 0))).pack(side='right')
        root.deiconify()
        root.lift()

    select()
