from .settings import *

# Test-only settings: keep environment settings (staging/production) free of
# test concessions. The Django test client uses the "testserver" host.
ALLOWED_HOSTS = [*ALLOWED_HOSTS, "testserver"]
