from storages.backends.s3 import S3Storage


class SecurityTokenWorkaroundS3Storage(S3Storage):
    """
    To solve the error `The provided token is malformed or otherwise invalid` running on lambda
    """

    def _get_security_token(self):
        return None


class PublicMediaStorage(SecurityTokenWorkaroundS3Storage):
    location = "media"
    file_overwrite = False
