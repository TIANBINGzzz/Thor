"""登记启动模块导入时打开的数据库，供服务启动失败的维护入口安全回滚。"""
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar


_startup_handles = ContextVar('startup_database_handles', default=None)


@contextmanager
def track_startup_database_handles():
    handles = ExitStack()
    token = _startup_handles.set(handles)
    try:
        yield handles
    finally:
        _startup_handles.reset(token)


def register_database_handle(handle):
    handles = _startup_handles.get()
    if handles is not None:
        handles.callback(_close_database_handle, handle)
    return handle


def _close_database_handle(handle):
    handle.close()
    worker = getattr(handle, 'thread', None)
    if worker is not None and worker.is_alive():
        raise RuntimeError('storage_observation_writer_did_not_stop')
