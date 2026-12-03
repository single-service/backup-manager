from datetime import datetime
from ftplib import FTP, error_perm as FTPError
import os
import boto3
import requests
import yadisk
import paramiko
from botocore.exceptions import NoCredentialsError, PartialCredentialsError


YANDEX_DISC_API = "https://cloud-api.yandex.net/v1/disk/virtual-disks/resources"


class S3StorageSerivce:
    def __init__(self, storage_instance):
        self.storage_instance = storage_instance
        self.s3 = None

    def _connect(self):
        self.s3 = boto3.client(
            's3',
            endpoint_url=self.storage_instance.host,
            aws_access_key_id=self.storage_instance.access_key,
            aws_secret_access_key=self.storage_instance.secret_key,
        )

    def upload_dump(self, filepath, db_name):
        error = None
        s3_file_path = None
        fileformat = filepath.split(".")[-1]
        now = datetime.now()
        dt = now.strftime("%Y-%m-%d_%H-%M-%S")

        try:
            self._connect()
            key = f'dumps/{db_name}/{dt}_{db_name}.{fileformat}'
            self.s3.upload_file(filepath, self.storage_instance.bucket_name, key)
            s3_file_path = key
        except FileNotFoundError:
            error = "File not found"
        except (NoCredentialsError, PartialCredentialsError):
            error = "Credentials are not valid"
        except Exception as e:
            error = str(e)
        return s3_file_path, error

    def delete_dump(self, filepath):
        try:
            self._connect()
            self.s3.delete_object(Bucket=self.storage_instance.bucket_name, Key=filepath)
        except Exception:
            return False
        return True

    def download_dump(self, s3_file_path):
        filename = s3_file_path.split("/")[-1]
        local_filepath = f"/tmp/{filename}"
        try:
            self._connect()
            self.s3.download_file(
                Bucket=self.storage_instance.bucket_name,
                Key=s3_file_path,
                Filename=local_filepath
            )
        except getattr(self.s3, "exceptions", object()).__dict__.get("NoSuchKey", Exception) as _:  # noqa
            return None, "File not found in S3"
        except (NoCredentialsError, PartialCredentialsError):
            return None, "Credentials are not valid"
        except Exception as e:
            return None, str(e)
        return local_filepath, None


class YandexDiskStorageSerivce:
    """
    secret_key = OAuth-токен (cloud_api:disk.read + cloud_api:disk.write)
    access_key = метка общего диска (vd_hash). Если пусто: обычный Яндекс Диск.
    Кладём в /dumps/<db_name>/<дата>_<db_name>.<ext>
    """

    def __init__(self, storage_instance):
        self.storage_instance = storage_instance
        if not self.storage_instance.secret_key:
            raise RuntimeError("Yandex Disk OAuth token is empty (use secret_key)")
        self.token = self.storage_instance.secret_key
        self.vd_hash = (self.storage_instance.access_key or "").strip()
        self.shared_disk = bool(self.vd_hash)
        self.headers = {"Authorization": f"OAuth {self.token}"}
        if not self.shared_disk:
            self._y = yadisk.YaDisk(token=self.storage_instance.secret_key)

    def upload_dump(self, filepath, db_name):
        if self.shared_disk:
            return self._upload_shared_disk(filepath, db_name)
        return self._upload_personal_dics(filepath, db_name)

    def delete_dump(self, filepath):
        if self.shared_disk:
            return self._delete_shared_disk(filepath)
        return self._delete_personal_dics(filepath)

    def download_dump(self, remote_path):
        if self.shared_disk:
            return self._download_shared_disk(remote_path)
        return self._download_personal_dics(remote_path)

    def _upload_personal_dics(self, filepath, db_name):
        error = None
        remote_path = None
        fileformat = filepath.split(".")[-1]
        now = datetime.now()
        dt = now.strftime("%Y-%m-%d_%H-%M-%S")
        try:
            if not self._y.exists("/dumps"):
                self._y.mkdir("/dumps")
            base = f"/dumps/{db_name}"
            if not self._y.exists(base):
                self._y.mkdir(base)
            remote_path = f"{base}/{dt}_{db_name}.{fileformat}"
            self._y.upload(filepath, remote_path)
        except FileNotFoundError:
            error = "File not found"
        except Exception as e:
            error = str(e)
        return remote_path, error

    def _delete_personal_dics(self, filepath):
        try:
            if self._y.exists(filepath):
                self._y.remove(filepath, permanently=True)
            return True
        except Exception:
            return False

    def _download_personal_dics(self, remote_path):
        filename = remote_path.split("/")[-1]
        local_filepath = f"/tmp/{filename}"
        try:
            if not self._y.exists(remote_path):
                return None, "File not found in Yandex Disk"
            self._y.download(remote_path, local_filepath)
        except Exception as e:
            return None, str(e)
        return local_filepath, None

    def _vd(self, path):
        """'/dumps/x' -> 'vd:<hash>:disk:/dumps/x'"""
        return f"vd:{self.vd_hash}:disk:/{path.lstrip('/')}"

    def _mkdirs_shared(self, path):
        cur = ""
        for part in path.strip("/").split("/"):
            cur = f"{cur}/{part}"
            r = requests.put(YANDEX_DISC_API, headers=self.headers,
                             params={"path": self._vd(cur)}, timeout=30)
            if r.status_code not in (201, 409):
                r.raise_for_status()

    def _upload_shared_disk(self, filepath, db_name):
        error = None
        remote_path = None
        try:
            if not os.path.isfile(filepath):
                raise FileNotFoundError(filepath)
            fileformat = filepath.split(".")[-1]
            dt = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            base = f"/dumps/{db_name}"
            path = f"{base}/{dt}_{db_name}.{fileformat}"

            self._mkdirs_shared(base)

            r = requests.get(f"{YANDEX_DISC_API}/upload", headers=self.headers,
                             params={"path": self._vd(path), "overwrite": "false"},
                             timeout=30)
            r.raise_for_status()
            href = r.json()["href"]

            with open(filepath, "rb") as f:
                u = requests.put(href, data=f, timeout=3600)
            u.raise_for_status()
            remote_path = path
        except FileNotFoundError:
            error = "File not found"
        except Exception as e:
            error = str(e)
        return remote_path, error

    def _download_shared_disk(self, remote_path):
        filename = remote_path.split("/")[-1]
        local_filepath = f"/tmp/{filename}"
        try:
            r = requests.get(f"{YANDEX_DISC_API}/download", headers=self.headers,
                             params={"path": self._vd(remote_path)}, timeout=30)
            if r.status_code == 404:
                return None, "File not found in Yandex Disk"
            r.raise_for_status()
            href = r.json()["href"]

            with requests.get(href, headers=self.headers, stream=True,
                              timeout=3600) as d:
                d.raise_for_status()
                with open(local_filepath, "wb") as f:
                    for chunk in d.iter_content(chunk_size=1024 * 1024):
                        f.write(chunk)
        except Exception as e:
            return None, str(e)
        return local_filepath, None

    def _delete_shared_disk(self, filepath):
        try:
            r = requests.delete(YANDEX_DISC_API, headers=self.headers,
                                params={"path": self._vd(filepath), "permanently": "true"},
                                timeout=30)
            if r.status_code == 403:
                r = requests.delete(YANDEX_DISC_API, headers=self.headers,
                                    params={"path": self._vd(filepath)}, timeout=30)
            if r.status_code == 404:
                return True
            r.raise_for_status()
            return True
        except Exception:
            return False


class FTPStorageService:
    """
    Использует FTP для хранения дампов.
    host - FTP сервер
    access_key - username
    secret_key - password
    bucket_name - базовый путь (например: /, /p1, /backups)
    Кладём в {bucket_name}/dumps/<operation_id>.<ext>
    """

    def __init__(self, storage_instance):
        self.storage_instance = storage_instance
        if not self.storage_instance.host:
            raise RuntimeError("FTP host is required")
        if not self.storage_instance.access_key:
            raise RuntimeError("FTP username is required (use access_key)")
        if not self.storage_instance.secret_key:
            raise RuntimeError("FTP password is required (use secret_key)")

        # Получаем базовый путь из bucket_name, по умолчанию "/"
        self.base_path = (self.storage_instance.bucket_name or "/").rstrip("/")
        if not self.base_path:
            self.base_path = "/"

    def _connect(self):
        """Создает и возвращает FTP соединение."""
        ftp = FTP()
        # Парсим host и port
        host_parts = self.storage_instance.host.split(":")
        host = host_parts[0]
        port = int(host_parts[1]) if len(host_parts) > 1 else 21

        ftp.connect(host, port)
        ftp.login(self.storage_instance.access_key, self.storage_instance.secret_key)
        return ftp

    def _ensure_directory(self, ftp, path):
        """Создает директорию если её нет."""
        dirs = path.strip("/").split("/")
        current = ""
        for d in dirs:
            if not d:
                continue
            current = f"{current}/{d}"
            try:
                ftp.cwd(current)
            except FTPError:
                try:
                    ftp.mkd(current)
                    ftp.cwd(current)
                except FTPError:
                    pass

    def upload_dump(self, filepath, db_name):
        error = None
        remote_path = None
        fileformat = filepath.split(".")[-1]
        now = datetime.now()
        dt = now.strftime("%Y-%m-%d_%H-%M-%S")
        try:
            ftp = self._connect()
            try:
                # Формируем полный путь: base_path/dumps
                dumps_dir = f"{self.base_path}/dumps/{db_name}/".replace("//", "/")

                # Создаем директорию dumps если нужно
                self._ensure_directory(ftp, dumps_dir)
                ftp.cwd(dumps_dir)

                # Загружаем файл
                filename = f"{dt}_{db_name}.{fileformat}"
                with open(filepath, "rb") as f:
                    ftp.storbinary(f"STOR {filename}", f)

                remote_path = f"{dumps_dir}/{filename}".replace("//", "/")
            finally:
                ftp.quit()
        except FileNotFoundError:
            error = "File not found"
        except FTPError as e:
            error = f"FTP error: {e}"
        except Exception as e:
            error = str(e)

        return remote_path, error

    def delete_dump(self, filepath):
        try:
            ftp = self._connect()
            try:
                ftp.delete(filepath)
                return True
            finally:
                ftp.quit()
        except Exception:
            return False

    def download_dump(self, remote_path):
        filename = remote_path.split("/")[-1]
        local_filepath = f"/tmp/{filename}"

        try:
            ftp = self._connect()
            try:
                with open(local_filepath, "wb") as f:
                    ftp.retrbinary(f"RETR {remote_path}", f.write)
            finally:
                ftp.quit()
        except FTPError as e:
            if "550" in str(e):
                return None, "File not found on FTP"
            return None, f"FTP error: {e}"
        except Exception as e:
            return None, str(e)

        return local_filepath, None


class SFTPStorageService:
    """
    Использует SFTP (SSH File Transfer Protocol) для хранения дампов.
    host - SFTP сервер (может содержать порт: host:port)
    access_key - username
    secret_key - password
    bucket_name - базовый путь (например: /, /p1, /backups)
    Кладём в {bucket_name}/dumps/<operation_id>.<ext>
    """

    def __init__(self, storage_instance):
        self.storage_instance = storage_instance
        if not self.storage_instance.host:
            raise RuntimeError("SFTP host is required")
        if not self.storage_instance.access_key:
            raise RuntimeError("SFTP username is required (use access_key)")
        if not self.storage_instance.secret_key:
            raise RuntimeError("SFTP password is required (use secret_key)")

        # Получаем базовый путь из bucket_name, по умолчанию "/"
        self.base_path = (self.storage_instance.bucket_name or "/").rstrip("/")
        if not self.base_path:
            self.base_path = "/"

    def _connect(self):
        """Создает и возвращает SFTP соединение."""
        # Парсим host и port
        host_parts = self.storage_instance.host.split(":")
        host = host_parts[0]
        port = int(host_parts[1]) if len(host_parts) > 1 else 22

        # Создаем SSH клиент
        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        ssh.connect(
            hostname=host,
            port=port,
            username=self.storage_instance.access_key,
            password=self.storage_instance.secret_key,
            timeout=30
        )

        # Открываем SFTP сессию
        sftp = ssh.open_sftp()
        # Сохраняем ссылку на SSH для правильного закрытия
        sftp._ssh_client = ssh
        return sftp

    def _ensure_directory(self, sftp, path):
        """Создает директорию если её нет."""
        dirs = path.strip("/").split("/")
        current = ""
        for d in dirs:
            if not d:
                continue
            current = f"{current}/{d}" if current else f"/{d}"
            try:
                sftp.stat(current)
            except IOError:
                try:
                    sftp.mkdir(current)
                except IOError:
                    pass

    def upload_dump(self, filepath, db_name):
        error = None
        remote_path = None
        fileformat = filepath.split(".")[-1]
        now = datetime.now()
        dt = now.strftime("%Y-%m-%d_%H-%M-%S")
        try:
            sftp = self._connect()
            try:
                # Формируем полный путь: base_path/dumps
                dumps_dir = f"{self.base_path}/dumps/{db_name}/".replace("//", "/")
                # Создаем директорию dumps если нужно
                self._ensure_directory(sftp, dumps_dir)
                # Загружаем файл
                filename = f"{dt}_{db_name}.{fileformat}"
                remote_file_path = f"{dumps_dir}/{filename}".replace("//", "/")
                sftp.put(filepath, remote_file_path)
                remote_path = remote_file_path
            finally:
                sftp.close()
                if hasattr(sftp, '_ssh_client'):
                    sftp._ssh_client.close()
        except FileNotFoundError:
            error = "File not found"
        except paramiko.SSHException as e:
            error = f"SSH error: {e}"
        except Exception as e:
            error = str(e)

        return remote_path, error

    def delete_dump(self, filepath):
        try:
            sftp = self._connect()
            try:
                sftp.remove(filepath)
                return True
            finally:
                sftp.close()
                if hasattr(sftp, '_ssh_client'):
                    sftp._ssh_client.close()
        except Exception:
            return False

    def download_dump(self, remote_path):
        filename = remote_path.split("/")[-1]
        local_filepath = f"/tmp/{filename}"

        try:
            sftp = self._connect()
            try:
                sftp.get(remote_path, local_filepath)
            finally:
                sftp.close()
                if hasattr(sftp, '_ssh_client'):
                    sftp._ssh_client.close()
        except IOError as e:
            if e.errno == 2:  # No such file
                return None, "File not found on SFTP"
            return None, f"SFTP IO error: {e}"
        except paramiko.SSHException as e:
            return None, f"SSH error: {e}"
        except Exception as e:
            return None, str(e)

        return local_filepath, None
