import subprocess
import os
import platform
import shutil
from datetime import datetime
from contextlib import asynccontextmanager
import logging
import socket
import asyncio
from pathlib import Path
import time
import uuid
import tempfile
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse, FileResponse
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
import uvicorn
import uvloop

try:
    import cloudscraper
    CLOUDSCRAPER_AVAILABLE = True
except ImportError:
    CLOUDSCRAPER_AVAILABLE = False

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[logging.StreamHandler()]
)
logger = logging.getLogger(__name__)

asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())

SCREENSHOT_DIR = Path("/tmp/screenshots")
STORE = {}
CLEANUP_INTERVAL = 30
FILE_EXPIRY = 60

QUALITY_SETTINGS = {
    "low": {"width": 1280, "height": 720},
    "hd": {"width": 1920, "height": 1080},
    "fhd": {"width": 1920, "height": 1080},
    "wqhd": {"width": 2560, "height": 1440}
}

templates = Jinja2Templates(directory="templates")

def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"

def find_browser():
    system = platform.system()
    
    if system == "Windows":
        paths = [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
        ]
    elif system == "Darwin":
        paths = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"
        ]
    else:
        browsers = ["google-chrome", "chromium", "chromium-browser", "microsoft-edge", "google-chrome-stable"]
        for browser in browsers:
            found = shutil.which(browser)
            if found:
                return found
        paths = [
            "/usr/bin/google-chrome",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            "/snap/bin/chromium",
            "/usr/bin/google-chrome-stable"
        ]
    
    for path in paths:
        if os.path.exists(path):
            return path
    
    return None

async def bypass_cloudflare(url):
    if not CLOUDSCRAPER_AVAILABLE:
        return None
    
    try:
        scraper = cloudscraper.create_scraper(
            browser={
                'browser': 'chrome',
                'platform': 'windows',
                'mobile': False
            }
        )
        
        logger.info(f"Attempting Cloudflare bypass for: {url}")
        
        loop = asyncio.get_event_loop()
        response = await loop.run_in_executor(None, lambda: scraper.get(url, timeout=15))
        
        if response.status_code == 200:
            temp_file = tempfile.NamedTemporaryFile(mode='w', suffix='.html', delete=False, dir='/tmp')
            temp_file.write(response.text)
            temp_file.close()
            logger.info(f"Cloudflare bypass successful, saved HTML to: {temp_file.name}")
            return temp_file.name
        
    except Exception as e:
        logger.warning(f"Cloudflare bypass failed: {str(e)}")
    
    return None

async def cleanup_expired_files():
    while True:
        try:
            await asyncio.sleep(CLEANUP_INTERVAL)
            now = time.time()
            dead_keys = []
            
            for fid, data in STORE.items():
                if now > data["exp"]:
                    try:
                        if os.path.exists(data["path"]):
                            os.remove(data["path"])
                            logger.info(f"Deleted expired file: {os.path.basename(data['path'])}")
                    except Exception as e:
                        logger.error(f"Error deleting file: {str(e)}")
                    dead_keys.append(fid)
            
            for fid in dead_keys:
                STORE.pop(fid, None)
                
        except Exception as e:
            logger.error(f"Cleanup error: {str(e)}")

@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting Screenshot API Server")
    logger.info(f"Server running on http://{get_local_ip()}:3674")
    logger.info(f"Local access: http://127.0.0.1:3674")
    logger.info(f"Network access: http://0.0.0.0:3674")
    
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    
    browser = find_browser()
    if browser:
        logger.info(f"Browser found: {browser}")
    else:
        logger.warning("No browser found - screenshots will fail")
    
    if CLOUDSCRAPER_AVAILABLE:
        logger.info("Cloudscraper enabled - Cloudflare bypass available")
    else:
        logger.warning("Cloudscraper not installed - install with: pip install cloudscraper")
    
    cleanup_task = asyncio.create_task(cleanup_expired_files())
    
    yield
    
    cleanup_task.cancel()
    logger.info("Shutting down Screenshot API Server")

app = FastAPI(lifespan=lifespan)

@app.get("/")
async def index():
    return FileResponse("templates/index.html")

@app.get("/web/ss")
async def screenshot_endpoint(url: str, quality: str = "hd", bypass: bool = False):
    try:
        if not url:
            raise HTTPException(status_code=400, detail="URL parameter is required")
        
        quality = quality.lower()
        if quality not in QUALITY_SETTINGS:
            raise HTTPException(
                status_code=400, 
                detail=f"Invalid quality. Choose from: {', '.join(QUALITY_SETTINGS.keys())}"
            )
        
        if not url.startswith(('http://', 'https://')):
            url = 'https://' + url
        
        browser = find_browser()
        if not browser:
            raise HTTPException(status_code=500, detail="No browser found on system")
        
        target_url = url
        temp_html_file = None
        
        if bypass and CLOUDSCRAPER_AVAILABLE:
            temp_html_file = await bypass_cloudflare(url)
            if temp_html_file:
                target_url = f"file://{temp_html_file}"
        elif bypass and not CLOUDSCRAPER_AVAILABLE:
            logger.warning("Cloudflare bypass requested but cloudscraper not installed")
        
        dimensions = QUALITY_SETTINGS[quality]
        width = dimensions["width"]
        height = dimensions["height"]
        
        fid = uuid.uuid4().hex
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        domain = url.split('//')[-1].split('/')[0].replace('www.', '').replace('.', '_')
        filename = f"{fid}_{domain}_{quality}_{timestamp}.png"
        output_path = SCREENSHOT_DIR / filename
        
        cmd = [
            browser,
            "--headless",
            "--disable-gpu",
            f"--screenshot={str(output_path)}",
            f"--window-size={width},{height}",
            "--hide-scrollbars",
            "--disable-dev-shm-usage",
            "--no-sandbox",
            "--disable-software-rasterizer",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-sync",
            "--metrics-recording-only",
            "--mute-audio",
            target_url
        ]
        
        logger.info(f"Capturing {quality.upper()} screenshot ({width}x{height}) for: {url}")
        
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        
        try:
            await asyncio.wait_for(process.wait(), timeout=30)
        except asyncio.TimeoutError:
            process.kill()
            if temp_html_file and os.path.exists(temp_html_file):
                os.remove(temp_html_file)
            raise HTTPException(status_code=504, detail="Screenshot timeout")
        
        if temp_html_file and os.path.exists(temp_html_file):
            os.remove(temp_html_file)
        
        if not output_path.exists():
            raise HTTPException(status_code=500, detail="Failed to generate screenshot")
        
        file_size = output_path.stat().st_size
        expiry = time.time() + FILE_EXPIRY
        
        STORE[fid] = {
            "path": str(output_path),
            "exp": expiry,
            "filename": filename
        }
        
        server_ip = get_local_ip()
        file_url = f"http://{server_ip}:3674/file/{fid}"
        
        logger.info(f"Screenshot created: {filename} ({file_size} bytes) - expires in {FILE_EXPIRY}s")
        
        return JSONResponse({
            "success": True,
            "url": url,
            "quality": quality.upper(),
            "resolution": f"{width}x{height}",
            "screenshot": file_url,
            "file_id": fid,
            "filename": filename,
            "size": file_size,
            "cloudflare_bypass": bypass and CLOUDSCRAPER_AVAILABLE,
            "expires_in": f"{FILE_EXPIRY} seconds",
            "timestamp": datetime.now().isoformat(),
            "dev": "@ISmartCoder",
            "updates": "@abirxdhackz"
        })
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/file/{fid}")
async def get_file(fid: str):
    if fid not in STORE:
        raise HTTPException(status_code=404, detail="File not found")
    
    data = STORE[fid]
    
    if time.time() > data["exp"]:
        try:
            if os.path.exists(data["path"]):
                os.remove(data["path"])
                logger.info(f"Deleted expired file on access: {os.path.basename(data['path'])}")
        except Exception:
            pass
        STORE.pop(fid, None)
        raise HTTPException(status_code=404, detail="File expired")
    
    if not os.path.exists(data["path"]):
        STORE.pop(fid, None)
        raise HTTPException(status_code=404, detail="File not found on disk")
    
    return FileResponse(
        data["path"],
        media_type="image/png",
        filename=data["filename"]
    )

if __name__ == "__main__":
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=3674,
        loop="uvloop",
        log_level="info",
        access_log=True
    )