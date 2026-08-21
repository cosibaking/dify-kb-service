import logging
from fastapi import APIRouter, HTTPException, Depends
from app.dify_client import DifyClient
from app.models import QueryRequest, QueryResponse, QueryRecord
from app.config import get_settings

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1", tags=["query"])


def get_dify_client() -> DifyClient:
    return DifyClient()


@router.post("/query", response_model=QueryResponse, summary="提交查询并完成召回")
async def query_knowledge_base(
    req: QueryRequest,
    client: DifyClient = Depends(get_dify_client),
):
    """
    知识库查询接口，支持两种召回模式：

    1. 直接检索（use_workflow=false）：
       直接调用 Dify 知识库检索 API，参数在请求体中指定。

    2. 工作流检索（use_workflow=true）：
       调用 Dify 工作流应用，工作流内部可自由编排检索流水线：
       知识检索节点 → Rerank → LLM 总结/改写 → 代码节点后处理 → 结束节点
       在 Dify 界面修改工作流即可改变流水线，无需改代码。
    """
    settings = get_settings()

    # ---- 模式一：通过 Dify 工作流检索（流水线可配置） ----
    if req.use_workflow:
        workflow_app_id = req.workflow_app_id or settings.default_workflow_app_id
        if not workflow_app_id:
            raise HTTPException(status_code=400, detail="use_workflow=true 但未配置 workflow_app_id")

        inputs = req.workflow_inputs or {"query": req.query}
        try:
            result = await client.run_workflow(workflow_app_id, inputs)
            # Dify 工作流 blocking 模式返回 data.outputs
            outputs = result.get("data", {}).get("outputs", {})

            # 尝试从工作流输出中提取检索记录
            records = []
            raw_records = outputs.get("records") or outputs.get("retrieval_result") or outputs.get("result")
            if isinstance(raw_records, list):
                for item in raw_records:
                    if isinstance(item, dict):
                        records.append(QueryRecord(
                            content=item.get("content", item.get("text", "")),
                            score=item.get("score", item.get("similarity", 0.0)),
                            title=item.get("title", item.get("document_name")),
                            metadata=item.get("metadata"),
                            segment_id=item.get("segment_id", item.get("id")),
                        ))

            return QueryResponse(
                success=True,
                query=req.query,
                records=records,
                total=len(records),
                workflow_output=outputs,
            )
        except Exception as e:
            logger.error(f"工作流检索失败: {e}")
            return QueryResponse(
                success=False,
                query=req.query,
                error=str(e),
            )

    # ---- 模式二：直接检索知识库 ----
    target_dataset = req.dataset_id or settings.default_dataset_id
    if not target_dataset:
        raise HTTPException(status_code=400, detail="未指定 dataset_id 且未配置默认知识库")

    try:
        result = await client.retrieve(
            dataset_id=target_dataset,
            query=req.query,
            top_k=req.top_k,
            score_threshold=req.score_threshold,
            search_method=req.search_method,
            reranking_enable=req.reranking_enable,
            reranking_model=req.reranking_model,
            metadata_filter=req.metadata_filter,
        )

        raw_records = result.get("records", [])
        records = []
        for item in raw_records:
            records.append(QueryRecord(
                content=item.get("content", ""),
                score=item.get("score", 0.0),
                title=item.get("title"),
                metadata=item.get("metadata"),
                segment_id=item.get("segment_id"),
            ))

        return QueryResponse(
            success=True,
            query=req.query,
            records=records,
            total=len(records),
        )
    except Exception as e:
        logger.error(f"检索失败: {e}")
        return QueryResponse(
            success=False,
            query=req.query,
            error=str(e),
        )
