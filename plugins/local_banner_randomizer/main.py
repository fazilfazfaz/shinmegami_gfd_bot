import asyncio
import getpass
import random
import sys
import time
import zlib
from asyncio import Task
from pathlib import Path
from typing import Optional

import discord
import pyzipper

from logger import logger
from plugins.base import BasePlugin

IMAGE_EXTENSIONS = {'.jpg', '.jpeg'}
SHUFFLE_COOLDOWN_SECONDS = 300
PASSWORD_ATTEMPTS = 3


def is_image_name(name: str) -> bool:
    return Path(name).suffix.lower() in IMAGE_EXTENSIONS


class DirectoryImageSource:
    def __init__(self, directory: Path):
        self.directory = directory

    def describe(self) -> str:
        return str(self.directory)

    def list_images(self) -> list[str]:
        # Re-read on every call so images can be added or removed while the bot runs.
        return [
            path.name for path in self.directory.iterdir()
            if path.is_file() and is_image_name(path.name)
        ]

    def read_image(self, name: str) -> bytes:
        return (self.directory / name).read_bytes()


class ZipImageSource:
    """Reads images from a zip, optionally encrypted (AES or legacy ZipCrypto).

    The archive is opened once at boot, so changes to the file need a bot restart.
    """

    def __init__(self, zip_path: Path):
        self.zip_path = zip_path
        self.zip_file = pyzipper.AESZipFile(zip_path)
        self.image_names = [
            info.filename for info in self.zip_file.infolist()
            if not info.is_dir()
            and not info.filename.startswith('__MACOSX/')
            and is_image_name(info.filename)
        ]

    def describe(self) -> str:
        return str(self.zip_path)

    def is_encrypted(self) -> bool:
        return any(info.flag_bits & 0x1 for info in self.zip_file.infolist())

    def try_password(self, password: str) -> bool:
        """Checks the password by decrypting the smallest image (ZipCrypto decrypts at ~1MB/s)."""
        self.zip_file.setpassword(password.encode('utf-8'))
        smallest = min(self.image_names, key=lambda name: self.zip_file.getinfo(name).file_size)
        try:
            self.zip_file.read(smallest)
            return True
        except (RuntimeError, zlib.error, pyzipper.BadZipFile):
            # Wrong ZipCrypto passwords occasionally pass the header check and fail
            # later during decompression instead, hence zlib.error / BadZipFile.
            return False

    def list_images(self) -> list[str]:
        return list(self.image_names)

    def read_image(self, name: str) -> bytes:
        return self.zip_file.read(name)


class LocalBannerRandomizer(BasePlugin):
    """Rotates the guild banner through JPEGs from a local directory or a (encrypted) zip.

    Enabled by setting BANNER_SOURCE_DIRECTORY or BANNER_SOURCE_ZIP (not both). Do not set
    BANNER_SOURCE_CHANNEL at the same time, otherwise both banner plugins would fight over the banner.
    The zip password, if any, is asked for on the terminal when the bot starts.
    """

    def __init__(self, client, config):
        super().__init__(client, config)
        self.source: Optional[DirectoryImageSource | ZipImageSource] = None
        self.update_frequency: int = 3600
        self.run_task: Optional[Task] = None
        self.last_banner_name: Optional[str] = None
        self.user_last_shuffle_time: dict[int, int] = {}
        # The zip password prompt has to happen here: __init__ runs before the bot connects,
        # whereas prompting in on_ready would block the event loop.
        self.source = self.create_source()

    def create_source(self) -> Optional[DirectoryImageSource | ZipImageSource]:
        # dotenv gives '' for `KEY=`, so check for a non-empty value rather than key presence.
        directory = self.config.get('BANNER_SOURCE_DIRECTORY')
        zip_path = self.config.get('BANNER_SOURCE_ZIP')
        if not directory and not zip_path:
            return None
        if self.config.get('BANNER_SOURCE_CHANNEL'):
            logger.error(
                'BANNER_SOURCE_CHANNEL is set together with BANNER_SOURCE_DIRECTORY/BANNER_SOURCE_ZIP; '
                'LocalBannerRandomizer will not start. Unset one of them.'
            )
            return None
        if directory and zip_path:
            logger.error(
                'Both BANNER_SOURCE_DIRECTORY and BANNER_SOURCE_ZIP are set; '
                'LocalBannerRandomizer will not start. Unset one of them.'
            )
            return None
        if directory:
            if not Path(directory).is_dir():
                logger.error(f'BANNER_SOURCE_DIRECTORY {directory} is not a directory')
                return None
            return DirectoryImageSource(Path(directory))
        return self.open_zip_source(Path(zip_path))

    @staticmethod
    def open_zip_source(zip_path: Path) -> Optional[ZipImageSource]:
        try:
            source = ZipImageSource(zip_path)
        except (OSError, pyzipper.BadZipFile) as e:
            logger.error(f'Could not open BANNER_SOURCE_ZIP {zip_path}: {e}')
            return None
        if not source.image_names:
            logger.error(f'No images found in {zip_path}')
            return None
        if not source.is_encrypted():
            return source
        if not sys.stdin or not sys.stdin.isatty():
            logger.error(
                f'{zip_path} is encrypted but there is no terminal to ask for the password; '
                'LocalBannerRandomizer will not start.'
            )
            return None
        for _ in range(PASSWORD_ATTEMPTS):
            password = getpass.getpass(f'Password for banner zip {zip_path.name}: ')
            if source.try_password(password):
                logger.info(f'Unlocked banner zip {zip_path.name} ({len(source.image_names)} images)')
                return source
            print('Wrong password.')
        logger.error(f'Wrong password for {zip_path} entered {PASSWORD_ATTEMPTS} times; '
                     'LocalBannerRandomizer will not start.')
        return None

    def on_ready(self):
        if self.is_ready():
            return
        if self.source is None:
            return
        if self.config.get('BANNER_UPDATE_FREQUENCY'):
            self.update_frequency = int(self.config['BANNER_UPDATE_FREQUENCY'])
        self.start_runner()

    async def on_message(self, message: discord.Message):
        if self.run_task is None:
            return
        message_content_lower = message.content.lower()
        if message_content_lower == '.shuffle':
            current_timestamp = int(time.time())
            author_id = message.author.id
            last_shuffle = self.user_last_shuffle_time.get(author_id)
            if last_shuffle is not None and current_timestamp - last_shuffle < SHUFFLE_COOLDOWN_SECONDS:
                await message.reply('You are too fast, slow down 🐢')
                return
            self.user_last_shuffle_time[author_id] = current_timestamp
            self.restart_runner()
            await message.reply('I\'ve jazzed it up 🎲')
        elif 'banner?' in message_content_lower:
            banner = self.client.guilds[0].banner
            if banner is None:
                await message.reply('There is no banner right now')
                return
            await message.reply(f'The banner is {banner.url}')

    async def run(self):
        while True:
            images = self.source.list_images()
            random.shuffle(images)
            # Avoid showing the same image twice in a row when there is a choice.
            if len(images) > 1 and images[0] == self.last_banner_name:
                images.append(images.pop(0))
            if not images:
                logger.warning(f'No images found in {self.source.describe()}')
            for name in images:
                logger.debug(f'Setting banner to {name}')
                try:
                    # Decrypting can take a moment, so keep it off the event loop.
                    image = await asyncio.to_thread(self.source.read_image, name)
                    await self.client.guilds[0].edit(banner=image)
                    self.last_banner_name = name
                    logger.info(f'Banner set to {name}')
                    break
                except Exception as e:
                    logger.error(f'Failed to set banner from {name}, {e}')
            await asyncio.sleep(self.update_frequency)

    def start_runner(self):
        self.run_task = asyncio.get_event_loop().create_task(self.run())

    def restart_runner(self):
        self.run_task.cancel()
        self.start_runner()
