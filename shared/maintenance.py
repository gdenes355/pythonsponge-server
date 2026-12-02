import os
import subprocess
import sys
from pathlib import Path
from typing import Tuple

import requests
from shared.server_settings import server_settings
from shared.logging import logger

class MaintenanceService:
    def __new__(cls):
        if not hasattr(cls, 'instance'):
            cls.instance = super(MaintenanceService, cls).__new__(cls)
        return cls.instance

    def get_private_ip(self):
        # get local IP address
        hostname = os.popen('hostname -I').read().strip()
        if hostname:
            return hostname.split()[0]
        else:
            return '0.0.0.0', 400

    def get_public_ip(self):
        requests.packages.urllib3.util.connection.HAS_IPV6 = False
        response = requests.get('https://ifconfig.co/ip')
        if response.status_code != 200:
            return '0.0.0.0', 400
        else:
            return response.text.strip()

    def get_uptime(self):
        with open('/proc/uptime', 'r') as f:
            return float(f.readline().split()[0])

    def restart_ws_server(self):
        logger.info(f'Restarting ws server')
        res = os.system(f'sudo /bin/systemctl restart ws_server.service')
        logger.info(f'Restart ws server result: {res}')
        return res

    def schedule_api_restart(self, delay_seconds: int = 1):
        """Restart fast_api_server after a short delay, so the current response can be sent first.

        systemd kills everything this process started when it stops the service, including the restart
        command itself, but by then the restart job is queued in systemd and completes anyway.
        """
        self._ensure_deployable()
        logger.info(f'Restarting fast_api_server in {delay_seconds}s')
        subprocess.Popen(
            ['bash', '-c', f'sleep {int(delay_seconds)}; sudo /bin/systemctl restart fast_api_server.service'],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    def redeploy_server(self) -> Path:
        """Start tools/redeploy.sh in the background and return the path of its log file.

        The script ends by restarting fast_api_server, which kills this process, so it can't be awaited.
        `flock -n` makes a second request a no-op while a redeploy is still running.
        """
        self._ensure_deployable()
        log_path = _DEPLOYED_DIR / 'redeploy-server.log'
        logger.info(f'Starting server redeploy, logging to {log_path}')
        with open(log_path, 'w') as log:
            subprocess.Popen(
                ['flock', '-n', str(_DEPLOYED_DIR / '.redeploy-server.lock'), 'bash', str(_TOOLS_DIR / 'redeploy.sh'), '--silent'],
                stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                start_new_session=True,  # don't die with the uvicorn worker that started it
            )
        return log_path

    def redeploy_frontend(self, timeout: int = 300) -> Tuple[bool, str]:
        """Run tools/redeploy-frontend.sh to completion. Returns (success, tail of output)."""
        self._ensure_deployable()
        logger.info('Starting frontend redeploy')
        try:
            res = subprocess.run(
                ['flock', '-n', str(_DEPLOYED_DIR / '.redeploy-frontend.lock'), 'bash', str(_TOOLS_DIR / 'redeploy-frontend.sh')],
                capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            logger.error('Frontend redeploy timed out')
            return False, f'timed out after {timeout}s'
        output = (res.stdout + res.stderr)[-2000:]
        logger.info(f'Frontend redeploy finished with code {res.returncode}')
        return res.returncode == 0, output

    def _ensure_deployable(self):
        if sys.platform != 'linux' or not _DEPLOYED_DIR.is_dir():
            raise RuntimeError('only available on a server installed via tools/install.sh')


_TOOLS_DIR = Path(__file__).resolve().parent.parent / 'tools'
_DEPLOYED_DIR = Path('/home/pythonsponge/deployed')  # matches the hard-coded paths in tools/*.sh