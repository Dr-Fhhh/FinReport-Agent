from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
from pathlib import Path
import re
import unicodedata
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import urljoin

import requests

from orchestration.state import CompanyMatch, DownloadResult, DownloadSpec
from services.company_catalog_service import CompanyCatalogService
from services.service_logging import get_service_logger


BACKEND_DIR = Path(__file__).resolve().parents[1]
FILES_BASE_DIR = BACKEND_DIR / "database" / "files"

CNINFO_QUERY_URL = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
CNINFO_STATIC_BASE_URL = "https://static.cninfo.com.cn/"

DEFAULT_HEADERS = {
    "Accept": "*/*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
    "Origin": "https://www.cninfo.com.cn",
    "Referer": "https://www.cninfo.com.cn/new/commonUrl/pageOfSearch?url=disclosure/list/search",
    "User-Agent": "Mozilla/5.0",
    "X-Requested-With": "XMLHttpRequest",
}

REPORT_TYPE_TO_CATEGORY = {
    "年度报告": "category_ndbg_szsh",
    "半年度报告": "category_bndbg_szsh",
    "一季度报告": "category_yjdbg_szsh",
    "三季度报告": "category_sjdbg_szsh",
}
REPORT_TYPE_ALIASES = {
    "年报": "年度报告",
    "半年报": "半年度报告",
    "中报": "半年度报告",
    "一季报": "一季度报告",
    "三季报": "三季度报告",
}
TITLE_KEYWORDS = {
    "年度报告": ("年度报告",),
    "半年度报告": ("半年度报告",),
    "一季度报告": ("一季度报告",),
    "三季度报告": ("三季度报告",),
}
TITLE_EXCLUDES = ("摘要", "英文版", "取消", "提示性公告", "已取消")
FORMAT_EXTENSIONS = {"PDF": ".pdf", "HTML": ".html", "XBRL": ".xbrl"}
SUPPORTED_FORMATS = tuple(FORMAT_EXTENSIONS)

logger = get_service_logger("services.cninfo")


class CNInfoDownloadService:
    TOP_SEARCH_URL = "https://www.cninfo.com.cn/new/information/topSearch/query"

    def __init__(self, *, max_workers: int = 4, timeout: int = 30) -> None:
        self.max_workers = max_workers
        self.timeout = timeout
        self.company_resolver = CompanyCatalogService()
        self.session = requests.Session()
        self.session.headers.update(DEFAULT_HEADERS)
        self._org_id_cache: Dict[str, str] = {}

    def close(self) -> None:
        self.session.close()

    def run(self, spec: DownloadSpec) -> DownloadResult:
        logger.info("download run spec=%s", spec)
        targets: List[CompanyMatch] = list(spec.companies)
        resolved_keys = {item.raw_name or item.company_name for item in targets}
        unresolved = [name for name in spec.company_queries if name not in resolved_keys]

        for raw_name in unresolved:
            match = self.company_resolver.resolve_company(raw_name)
            if match:
                match.raw_name = raw_name
                targets.append(match)

        if not targets:
            unresolved_text = "、".join(spec.company_queries) if spec.company_queries else "未提供公司名称"
            return DownloadResult(success=False, summary=f"没有识别到可下载的公司：{unresolved_text}。")
        if spec.start_year is None or spec.end_year is None:
            return DownloadResult(success=False, summary="请明确年份，例如“下载平安银行2024年半年度财报”或“下载2023-2024年年报”。")

        results: List[Dict[str, Any]] = []
        for company in targets:
            if not company.download_code:
                results.append(
                    {
                        "success": False,
                        "company_name": company.company_name,
                        "error_type": "unsupported_company",
                        "error": "没有可用的证券代码，暂时无法下载。",
                    }
                )
                continue
            try:
                results.append(
                    self.download_reports(
                        stock_code=company.download_code,
                        company_name=company.company_short_name or company.company_name,
                        report_type=spec.report_type,
                        start_year=spec.start_year,
                        end_year=spec.end_year,
                        file_format=spec.file_format,
                        auto_process=spec.auto_process,
                    )
                )
            except Exception as exc:
                logger.exception("download runtime error company=%s", company.company_name)
                results.append({"success": False, "company_name": company.company_name, "error_type": "runtime_error", "error": str(exc)})

        success = any(result.get("success") for result in results)
        return DownloadResult(success=success, summary=self._format_summary(spec, results), details={"results": results})

    def normalize_report_type(self, report_type: str) -> str:
        report_type = (report_type or "").strip()
        return REPORT_TYPE_ALIASES.get(report_type, report_type)

    def validate_params(self, *, stock_code: Optional[str], report_type: str, start_year: int, end_year: int, file_format: str) -> str:
        normalized_report_type = self.normalize_report_type(report_type)
        if not stock_code or not re.fullmatch(r"\d{6}", stock_code):
            raise ValueError("stock_code 必须是 6 位数字。")
        if normalized_report_type not in REPORT_TYPE_TO_CATEGORY:
            raise ValueError(f"不支持的报告类型：{report_type}")
        if start_year > end_year:
            raise ValueError("开始年份不能大于结束年份。")
        if file_format.upper() not in SUPPORTED_FORMATS:
            raise ValueError(f"不支持的文件格式：{file_format}")
        return normalized_report_type

    def _request_with_retry(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        last_error: Optional[Exception] = None
        for _ in range(3):
            try:
                response = self.session.request(method, url, timeout=self.timeout, **kwargs)
                response.raise_for_status()
                return response
            except Exception as exc:
                last_error = exc
        assert last_error is not None
        raise last_error

    def _resolve_org_id(self, stock_code: str) -> Optional[str]:
        """通过巨潮 topSearch 接口获取真实的 orgId，带缓存和回退。"""
        if stock_code in self._org_id_cache:
            return self._org_id_cache[stock_code]
        try:
            resp = self._request_with_retry(
                "POST", self.TOP_SEARCH_URL,
                data={"keyWord": stock_code, "maxNum": "10"},
            )
            results = resp.json()
            for item in results:
                code = str(item.get("code") or "")
                if code == stock_code:
                    org_id = str(item.get("orgId") or "")
                    if org_id:
                        self._org_id_cache[stock_code] = org_id
                        logger.info("resolve_org_id stock=%s org_id=%s", stock_code, org_id)
                        return org_id
        except Exception:
            logger.warning("resolve_org_id failed stock=%s, using fallback", stock_code)
        fallback = f"gssh0{stock_code}" if stock_code.startswith(("600", "601", "603", "605", "688", "689")) else f"gssz0{stock_code}"
        self._org_id_cache[stock_code] = fallback
        return fallback

    def _build_query_payload(self, *, stock_code: str, report_type: str, start_year: int, end_year: int, page_num: int) -> Dict[str, str]:
        column = "sse" if stock_code.startswith(("600", "601", "603", "605", "688", "689")) else "szse"
        org_id = self._resolve_org_id(stock_code) or f"gssz0{stock_code}"
        query_end_year = end_year + 1 if report_type == "年度报告" else end_year
        return {
            "pageNum": str(page_num),
            "pageSize": "30",
            "column": column,
            "tabName": "fulltext",
            "plate": "",
            "stock": f"{stock_code},{org_id}",
            "searchkey": "",
            "secid": "",
            "category": REPORT_TYPE_TO_CATEGORY[report_type],
            "trade": "",
            "seDate": f"{start_year}-01-01~{query_end_year}-12-31",
            "sortName": "",
            "sortType": "",
            "isHLtitle": "true",
        }

    def _request_page(self, payload: Dict[str, str]) -> Dict[str, Any]:
        data = self._request_with_retry("POST", CNINFO_QUERY_URL, data=payload).json()
        if not isinstance(data, dict):
            raise ValueError("CNINFO 返回了无效响应。")
        return data

    @staticmethod
    def _normalize_text(value: Any) -> str:
        return re.sub(r"\s+", "", str(value or ""))

    def _extract_report_year(self, announcement: Dict[str, Any]) -> Optional[int]:
        title = self._normalize_text(announcement.get("announcementTitle") or announcement.get("shortTitle") or "")
        match = re.search(r"(20\d{2})年", title)
        return int(match.group(1)) if match else None

    def _matches_report_type(self, announcement: Dict[str, Any], report_type: str) -> bool:
        title = self._normalize_text(announcement.get("announcementTitle") or announcement.get("shortTitle") or "")
        return any(keyword in title for keyword in TITLE_KEYWORDS[report_type]) and not any(excluded in title for excluded in TITLE_EXCLUDES)

    def query_announcements(self, *, stock_code: str, report_type: str, start_year: int, end_year: int, file_format: str = "PDF") -> List[Dict[str, Any]]:
        first_page = self._request_page(self._build_query_payload(stock_code=stock_code, report_type=report_type, start_year=start_year, end_year=end_year, page_num=1))
        pages = [first_page]
        for page_num in range(2, int(first_page.get("totalpages") or 1) + 1):
            pages.append(self._request_page(self._build_query_payload(stock_code=stock_code, report_type=report_type, start_year=start_year, end_year=end_year, page_num=page_num)))

        announcements: List[Dict[str, Any]] = []
        for page in pages:
            for announcement in page.get("announcements") or []:
                if str(announcement.get("secCode") or "") != stock_code:
                    continue
                if not self._matches_report_type(announcement, report_type):
                    continue
                year = self._extract_report_year(announcement)
                if year is None or not (start_year <= year <= end_year):
                    continue
                adjunct_url = str(announcement.get("adjunctUrl") or "").lower()
                if not adjunct_url.endswith(FORMAT_EXTENSIONS[file_format.upper()]):
                    continue
                announcements.append(announcement)
        logger.info("query_announcements stock=%s type=%s count=%s", stock_code, report_type, len(announcements))
        return sorted(announcements, key=lambda item: int(item.get("announcementTime") or 0), reverse=True)

    def query_available_report_years(self, *, stock_code: str, report_type: str, file_format: str = "PDF") -> List[int]:
        current_year = datetime.now().year
        items = self.query_announcements(stock_code=stock_code, report_type=report_type, start_year=current_year - 5, end_year=current_year + 1, file_format=file_format)
        return sorted({year for item in items if (year := self._extract_report_year(item)) is not None})

    def _download_one(self, announcement: Dict[str, Any], target_dir: Path, file_format: str, auto_process: bool, company_short_name: str = "", report_type: str = "") -> Dict[str, Any]:
        title = str(announcement.get("announcementTitle") or announcement.get("shortTitle") or "unknown_report")
        adjunct_url = str(announcement.get("adjunctUrl") or "")
        if not adjunct_url:
            return {"success": False, "title": title, "error": "公告缺少附件下载地址。"}

        extension = FORMAT_EXTENSIONS[file_format.upper()]
        year = self._extract_report_year(announcement) or "unknown"
        period = report_type.removesuffix("报告") if report_type else "报告"
        safe_name = f"{company_short_name}_{year}_{period}财报" if company_short_name else re.sub(r'[<>:"/\\|?*]', "_", title).strip() or "report"
        file_path = target_dir / f"{safe_name}{extension}"
        if file_path.exists():
            return {"success": True, "title": title, "file_path": str(file_path), "skipped": True}

        response = self._request_with_retry("GET", urljoin(CNINFO_STATIC_BASE_URL, adjunct_url.lstrip("/")))
        file_path.write_bytes(response.content)

        processed = False
        if auto_process:
            from services.ingestion_service import process_financial_report
            process_financial_report(str(file_path))
            processed = True
        return {"success": True, "title": title, "file_path": str(file_path), "processed": processed, "skipped": False}

    def _empty_result(
        self,
        *,
        stock_code: Optional[str],
        company_name: Optional[str],
        report_type: str,
        start_year: Optional[int],
        end_year: Optional[int],
        file_format: str,
        success: bool,
        error_type: Optional[str] = None,
        error: Optional[str] = None,
        available_years: Optional[List[int]] = None,
    ) -> Dict[str, Any]:
        return {
            "success": success,
            "error_type": error_type,
            "error": error,
            "stock_code": stock_code,
            "company_name": company_name,
            "report_type": report_type,
            "file_format": file_format,
            "start_year": start_year,
            "end_year": end_year,
            "available_years": available_years or [],
            "total_announcements": 0,
            "downloaded_count": 0,
            "skipped_count": 0,
            "failed_count": 0,
            "downloaded_files": [],
            "skipped_files": [],
            "failed_files": [],
        }

    def download_reports(
        self,
        *,
        stock_code: str,
        company_name: Optional[str] = None,
        report_type: str = "年度报告",
        start_year: Optional[int] = None,
        end_year: Optional[int] = None,
        file_format: str = "PDF",
        auto_process: bool = False,
    ) -> Dict[str, Any]:
        current_year = datetime.now().year
        start_year = start_year or current_year - 5
        end_year = end_year or current_year
        file_format = file_format.upper()

        try:
            normalized_report_type = self.validate_params(stock_code=stock_code, report_type=report_type, start_year=start_year, end_year=end_year, file_format=file_format)
            announcements = self.query_announcements(stock_code=stock_code, report_type=normalized_report_type, start_year=start_year, end_year=end_year, file_format=file_format)
        except ValueError as exc:
            logger.warning("download validation error stock=%s error=%s", stock_code, exc)
            return self._empty_result(stock_code=stock_code, company_name=company_name, report_type=report_type, start_year=start_year, end_year=end_year, file_format=file_format, success=False, error_type="validation_error", error=str(exc))
        except Exception as exc:
            logger.exception("download network/query error stock=%s", stock_code)
            return self._empty_result(stock_code=stock_code, company_name=company_name, report_type=report_type, start_year=start_year, end_year=end_year, file_format=file_format, success=False, error_type="network_error", error=str(exc))

        if not announcements:
            available_years = []
            try:
                available_years = self.query_available_report_years(stock_code=stock_code, report_type=normalized_report_type, file_format=file_format)
            except Exception:
                logger.exception("query_available_report_years failed stock=%s", stock_code)
            return self._empty_result(
                stock_code=stock_code,
                company_name=company_name,
                report_type=normalized_report_type,
                start_year=start_year,
                end_year=end_year,
                file_format=file_format,
                success=False,
                error_type="not_found",
                error="未找到符合条件的巨潮公告。",
                available_years=available_years,
            )

        raw_sec_name = str(announcements[0].get("secName") or stock_code)
        folder_name = re.sub(r"\s+", "", unicodedata.normalize("NFKC", raw_sec_name))
        target_dir = FILES_BASE_DIR / "_pending" / "downloads" / folder_name
        target_dir.mkdir(parents=True, exist_ok=True)
        downloaded_files: List[Dict[str, Any]] = []
        skipped_files: List[Dict[str, Any]] = []
        failed_files: List[Dict[str, Any]] = []

        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            futures = [executor.submit(self._download_one, announcement, target_dir, file_format, auto_process, folder_name, normalized_report_type) for announcement in announcements]
            for future in as_completed(futures):
                try:
                    result = future.result()
                except Exception as exc:
                    failed_files.append({"success": False, "error": str(exc)})
                    continue
                if result.get("skipped"):
                    skipped_files.append(result)
                elif result.get("success"):
                    downloaded_files.append(result)
                else:
                    failed_files.append(result)

        result = self._empty_result(stock_code=stock_code, company_name=company_name or target_dir.name, report_type=normalized_report_type, start_year=start_year, end_year=end_year, file_format=file_format, success=True)
        result.update(
            {
                "total_announcements": len(announcements),
                "downloaded_count": len(downloaded_files),
                "skipped_count": len(skipped_files),
                "failed_count": len(failed_files),
                "downloaded_files": downloaded_files,
                "skipped_files": skipped_files,
                "failed_files": failed_files,
            }
        )
        logger.info("download complete stock=%s type=%s downloaded=%s skipped=%s failed=%s", stock_code, normalized_report_type, len(downloaded_files), len(skipped_files), len(failed_files))
        return result

    def _format_summary(self, spec: DownloadSpec, results: List[dict]) -> str:
        lines: List[str] = []
        today = date.today().isoformat()
        for result in results:
            company_name = result.get("company_name") or "未识别公司"
            if result.get("success"):
                line = f"{company_name} 的 {spec.report_type} 下载完成，新增 {result.get('downloaded_count', 0)} 份，已存在跳过 {result.get('skipped_count', 0)} 份。"
                processed_count = sum(1 for item in result.get("downloaded_files", []) if item.get("processed"))
                if processed_count:
                    line += f" 已自动导入 {processed_count} 份。"
                lines.append(line)
                continue

            error_type = result.get("error_type") or ""
            error = result.get("error") or "未知错误"
            if error_type == "not_found" and result.get("available_years"):
                years_text = "、".join(str(year) for year in result["available_years"][-6:])
                error = f"截至 {today}，没有找到指定年份的报告；近年可用年份包括：{years_text}。"
            lines.append(f"{company_name} 下载失败：{error}")
        return "\n".join(lines) if lines else "没有执行任何下载任务。"


def download_financial_reports(**kwargs: Any) -> Dict[str, Any]:
    service = CNInfoDownloadService()
    try:
        return service.download_reports(**kwargs)
    finally:
        service.close()


def download_reports_standalone(**kwargs: Any) -> Dict[str, Any]:
    return download_financial_reports(**kwargs)


def batch_download_reports(tasks: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [download_financial_reports(**task) for task in tasks]



if __name__ == "__main__":
    # 示例调用
    # service = CNInfoDownloadService()
    result = download_financial_reports(
        stock_code="300750",
        company_name="宁德时代新能源科技股份有限公司",
        # stock_code="000001",
        # company_name="平安银行股份有限公司",
        report_type="年度报告",
        start_year=2025,
        end_year=2025,
        file_format="PDF",
        auto_process=False,
    )
    print(result)