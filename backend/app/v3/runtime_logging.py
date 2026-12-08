"""服务级轮转日志：每个角色单独文件；控制台日志继续由启动方式管理。"""
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path


def configure_runtime_logging(directory,role):
    if role not in ('api','worker'):raise ValueError('invalid logging role')
    directory=Path(directory)
    directory.mkdir(parents=True,exist_ok=True)
    filename=directory/f'{role}.runtime.log'
    root=logging.getLogger()
    # 同一进程重复装配应用时不重复添加 handler。
    if any(getattr(h,'baseFilename',None)==str(filename.absolute()) for h in root.handlers):return
    handler=RotatingFileHandler(filename,maxBytes=10*1024*1024,backupCount=5,encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s %(message)s'))
    handler.setLevel(logging.INFO)
    root.addHandler(handler)
    if root.level>logging.INFO:root.setLevel(logging.INFO)
    # Uvicorn 的 access 和父 logger 默认不向 root 传播，需单独接入文件输出。
    for name in ('uvicorn','uvicorn.access'):
        logger=logging.getLogger(name)
        if not logger.propagate:logger.addHandler(handler)
    # HTTP 库默认请求日志可能带 URL 查询参数；只保留警告级别。
    for name in ('httpx','httpcore'):logging.getLogger(name).setLevel(logging.WARNING)
    logging.getLogger(__name__).info('v3_%s_logging_ready',role)
