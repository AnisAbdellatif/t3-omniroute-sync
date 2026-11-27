"""
t3-omniroute-sync — set up OmniRoute as a provider in T3 Code.

Just run:   t3-omniroute-sync   (or, from a clone: python3 sync.py)

The wizard will:
  1. ask for your OmniRoute address and API key
  2. fetch the models your OmniRoute actually serves (live catalog)
  3. let you tick the providers / models you want (arrow keys + space)
  4. create the ~/claude_omniroute folder and register an "Omniroute"
     Claude provider in T3 Code (with a backup of your T3 settings)

Only the Python 3.8+ standard library is used — nothing to install.
"""

__version__ = "0.5.0"
