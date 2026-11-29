#!/usr/bin/env python3
"""Configure, build, and submit the CAM7 VIIRS, ERA5, and QFED run on AMI."""

import sys

from deploy_cesm3 import main


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], experiment=True))
