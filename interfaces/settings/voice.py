"""Desktop voice controls and one-phrase-at-a-time local enrollment."""

import tkinter as tk
from tkinter import messagebox, ttk


class VoiceOptions:
    def __init__(self, app):
        self.app = app
        self.window = tk.Toplevel(app.root)
        self.window.title("FRIDAY Voice")
        self.window.transient(app.root)
        self.window.grab_set()
        frame = ttk.Frame(self.window, padding=18)
        frame.grid(sticky="nsew")
        self.flags = {}
        for row, (key, label) in enumerate((("microphone", "Allow the laptop microphone"),
                                            ("muted", "Mute spoken replies"),
                                            ("verify_speaker", "Match my voice before running commands"))):
            self.flags[key] = tk.BooleanVar(frame)
            ttk.Checkbutton(frame, text=label, variable=self.flags[key]).grid(row=row, columnspan=2, sticky="w")
        ttk.Label(frame, text="Piper voice").grid(row=3, sticky="w")
        self.voice = ttk.Combobox(frame, state="readonly", width=28)
        self.voice.grid(row=3, column=1, sticky="ew")
        self.numbers = {}
        for row, (key, label, low, high, step) in enumerate((
                ("sensitivity", "Wake threshold (lower picks up more)", .05, .95, .05),
                ("cooldown", "Wake cooldown (seconds)", 0, 30, .5)), start=4):
            ttk.Label(frame, text=label).grid(row=row, sticky="w", padx=(0, 15))
            self.numbers[key] = ttk.Spinbox(frame, from_=low, to=high, increment=step, width=8)
            self.numbers[key].grid(row=row, column=1, sticky="w")
        self.warning, self.note, self.status = (tk.StringVar(frame) for _ in range(3))
        for row, value in enumerate((self.warning, self.note, self.status), start=6):
            ttk.Label(frame, textvariable=value, wraplength=440, justify="left").grid(
                row=row, columnspan=2, sticky="w", pady=(9, 0))
        buttons = ttk.Frame(frame)
        buttons.grid(row=9, columnspan=2, sticky="w", pady=(12, 0))
        self.record = ttk.Button(buttons, text="Record phrase", command=self.enroll)
        self.remove = ttk.Button(buttons, text="Delete voice profile", command=lambda: self.enroll(delete=True))
        self.save = ttk.Button(buttons, text="Save settings", command=self.write)
        for button in (self.record, self.remove, self.save):
            button.pack(side="left", padx=(0, 7))
            button.configure(state="disabled")
        self.window.bind("<Escape>", lambda event: self.window.destroy())
        self.app.submit(self.app.client.voice, self.loaded)

    def loaded(self, data, error):
        if not self.window.winfo_exists():
            return
        if error:
            self.status.set(str(error))
            return
        for key, value in self.flags.items():
            value.set(data[key])
        for key, entry in self.numbers.items():
            entry.set(str(data[key]))
        self.current_voice = data["voice"]
        self.voice.configure(values=data["voices"])
        self.voice.set(self.current_voice)
        self.warning.set(data["speaker_warning"])
        self.save.configure(state="normal")
        self.enrolled(data["enrollment"], None)

    def write(self):
        values = {key: value.get() for key, value in self.flags.items()}
        try:
            values.update({key: float(entry.get()) for key, entry in self.numbers.items()})
        except ValueError:
            self.status.set("Enter a numeric wake threshold and cooldown.")
            return
        if self.voice.get() != self.current_voice:
            values["voice"] = self.voice.get()
        self.save.configure(state="disabled")
        self.status.set("Saving settings…")
        self.app.submit(lambda: self.app.client.voice(values), self.saved)

    def saved(self, data, error):
        if self.window.winfo_exists():
            self.save.configure(state="normal")
            self.loaded(data, error)
            if not error:
                self.status.set("Settings saved.")

    def enroll(self, delete=False):
        if delete and not messagebox.askyesno("Delete voice profile", "Delete your saved voice embedding?",
                                              parent=self.window):
            return
        self.record.configure(state="disabled")
        self.remove.configure(state="disabled")
        self.status.set("Deleting profile…" if delete else "Speak the phrase now.")
        self.app.submit(lambda: self.app.client.voice_enrollment(delete), self.enrolled)

    def enrolled(self, data, error):
        if not self.window.winfo_exists():
            return
        if error:
            self.status.set(str(error))
            self.record.configure(state="normal")
            self.remove.configure(state="normal")
            return
        self.status.set("")
        self.record.configure(state="normal" if data["model_ready"] else "disabled")
        self.remove.configure(state="normal" if data["enrolled"] or data["recorded"] else "disabled")
        if not data["model_ready"]:
            text = "Install the local ECAPA model to enroll a voice."
        elif data["phrase"] is None:
            text = "Your voice profile is enrolled. Enable voice matching and save when ready."
        else:
            text = f'Phrase {data["recorded"] + 1} of {data["total"]} · {data["phrase"]}'
            if data["enrolled"]:
                text = "A voice profile is saved. Record a new set to replace it.\n" + text
        self.note.set(text)
