from contextlib import contextmanager
from socket import create_connection

import paramiko
from app.config import settings


class SFTPClient:

    @contextmanager
    def connect(self):
        with create_connection((settings.SFTP_HOST, settings.SFTP_PORT), timeout=8) as sock:
            with paramiko.Transport(sock) as transport:
                transport.banner_timeout = 8
                transport.auth_timeout = 8
                transport.channel_timeout = 8
                transport.connect(username=settings.SFTP_USERNAME, password=settings.SFTP_PASSWORD)
                with paramiko.SFTPClient.from_transport(transport) as sftp:
                    sftp.get_channel().settimeout(10)
                    yield sftp

    def list_files(self, location: str):

        if location not in settings.LOCATIONS:
            raise ValueError("Invalid location")

        path = settings.LOCATIONS[location]["path"]

        with self.connect() as sftp:
            return sftp.listdir_attr(path)

    def download_file(self, location: str, filename: str, local_path: str):

        if location not in settings.LOCATIONS:
            raise ValueError("Invalid location")

        path = settings.LOCATIONS[location]["path"]
        remote_file = f"{path}/{filename}"

        with self.connect() as sftp:
            sftp.get(remote_file, local_path)
