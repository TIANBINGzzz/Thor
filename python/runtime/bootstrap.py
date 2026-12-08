"""正式入口：启动 YAML 只负责连接配置库及宿主机参数。"""
from runtime.application_config import load_application, install_application
from runtime.deployment_config import initialize_deployment
from runtime.config_store import configure_store
from runtime.config_schema import check_config_database
from runtime.run_schema import check_run_database


def initialize_runtime(*, config_path=None):
    document = load_application(config_path)
    return initialize_runtime_from_store(document, configure_store(document['config-database']))


def initialize_runtime_from_store(document, store):
    install_application(document)
    check_config_database(store.engine)
    check_run_database(document['server']['run-db'])
    return initialize_deployment()


def create_app():
    initialize_runtime()
    from server import app
    return app
