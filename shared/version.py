# Server API version. A float so clients can feature-gate with a simple comparison
# (e.g. `if (serverVersion >= 1.2)`). Bump the sub-version for each feature release.
# Note: floats can't distinguish 1.1 from 1.10, so go 1.9 -> 1.11 rather than 1.10.
SERVER_VERSION = 1.0
