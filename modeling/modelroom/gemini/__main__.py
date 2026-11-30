import sys

from . import decide, grade

if __name__ == "__main__":
    cmd, rest = (sys.argv[1] if len(sys.argv) > 1 else ""), sys.argv[2:]
    if cmd == "decide":
        raise SystemExit(decide.main(rest))
    if cmd == "grade":
        raise SystemExit(grade.main(rest))
    print("usage: python -m modelroom.gemini {decide|grade} [--league nba,nfl]")
    raise SystemExit(2)
