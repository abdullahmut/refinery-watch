"""python -m refinery_watch.extract run [--limit 50]"""

import sys

from refinery_watch.extract.pipeline import main

sys.exit(main())
