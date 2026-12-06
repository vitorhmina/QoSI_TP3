"""Loads the trained model, and loads it again if the file changes."""
import json
import os


class Model:
    """The model used by the classifier daemon (model.joblib, made by train.py)."""

    def __init__(self, path):
        self.path = path
        self.mtime = None  # when the loaded file was written
        self.clf = None    # the scikit-learn model, None until it is loaded
        self.meta = {}     # model.meta.json: type, accuracy, training date...

    @property
    def ok(self):
        """True if there is a model loaded."""
        return self.clf is not None

    def reload(self):
        """Returns True if a new model was loaded."""
        # the daemon calls this twice per second; it only loads the file when it changed,
        # so a model made by "vnf.py train" is used without restarting the VNF
        try:
            mtime = os.stat(self.path).st_mtime_ns
        except OSError:
            # no model file
            self.clf = None
            self.mtime = None
            return False
        if mtime == self.mtime:
            return False  # same file as before

        import joblib  # joblib saves and loads scikit-learn models
        try:
            self.clf = joblib.load(self.path)
            self.mtime = mtime
        except Exception:
            self.clf = None
            return False

        try:
            with open(os.path.splitext(self.path)[0] + ".meta.json") as f:
                self.meta = json.load(f)
        except (OSError, ValueError):
            self.meta = {}
        return True

    def predict(self, vec):
        """Returns the class and its probability."""
        # predict_proba gives one probability per class, e.g. [bulk 0.0, video 0.02, voip 0.98]
        probs = self.clf.predict_proba([vec])[0]
        best = probs.argmax()  # position of the highest one
        return str(self.clf.classes_[best]), float(probs[best])  # e.g. ("voip", 0.98)

    def describe(self):
        """Short text for the log and status, e.g. "tree, N training flows, holdout accuracy 99.7%"."""
        if not self.ok:
            return "no model"
        m = self.meta.get("metrics", {})
        return (f"{self.meta.get('model', '?')}, {m.get('train_flows', '?')} training flows, "
                f"holdout accuracy {m.get('accuracy', 0) * 100:.1f}%")
