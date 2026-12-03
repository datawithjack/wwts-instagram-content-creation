"""Refresh the Meta publishing token. Run weekly by wwts-igtoken.timer on the VM (#49).

    python refresh_token.py                      # routine refresh
    python refresh_token.py --bootstrap <token>  # start from a short-lived Explorer token
"""
import argparse
import sys
from pathlib import Path

from pipeline.token_refresh import refresh

parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
parser.add_argument("--bootstrap", metavar="TOKEN",
                    help="short-lived user token from the Graph API Explorer")
args = parser.parse_args()
sys.exit(0 if refresh(Path(__file__).parent / ".env", user_token=args.bootstrap) else 1)
