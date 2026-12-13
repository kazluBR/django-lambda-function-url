from storages.backends.s3 import S3Storage


class PublicMediaStorage(S3Storage):
    """Media storage on S3, authenticated by the Lambda execution role.

    No access keys are configured anywhere: boto3 picks up the temporary
    credentials of the function's IAM role, session token included.
    """

    location = "media"
    file_overwrite = False
