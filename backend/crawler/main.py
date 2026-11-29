import logging

from common.dependencies import (
    get_file_storage_service,
    get_s3_intake_client,
    get_task_scheduling_service,
)

from crawler.dependencies import get_file_indexing_priority_service, init
from crawler.s3_crawler import S3Crawler
from crawler.settings import CrawlerType, settings

logger = logging.getLogger(__name__)

init()

match settings.crawler_type:
    case CrawlerType.S3_CRAWLER:
        logger.info(
            "Initializing S3Crawler — bucket: '%s', alias: '%s'",
            settings.intake_storage.bucket_name,
            settings.s3_bucket_alias,
        )
        s3_client = get_s3_intake_client()
        s3_crawler = S3Crawler(
            s3_client,
            settings.intake_storage.bucket_name,
            settings.s3_bucket_alias,
            get_file_storage_service(),
            get_task_scheduling_service(),
            get_file_indexing_priority_service(),
        )
        s3_crawler.crawl()
