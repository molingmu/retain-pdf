# DeepSeek OCR

在「接口设置」选择 DeepSeek OCR，填写独立的 API Key。翻译接口使用官方主机 `api.deepseek.com` 时，首次配置可以留空并复用翻译 Key。检测按钮只验证 Key 的模型接口连通性。实际识别会把文件发送到 [DeepSeek 官方 OCR 接口](https://api-docs.deepseek.com/zh-cn/guides/ocr/)，按服务商规则计费。

## 请求

使用本地 PDF 上传流程，设置 `ocr.provider` 为 `deepseek_ocr`。服务端可通过环境变量 `RETAIN_DEEPSEEK_OCR_API_TOKEN` 提供凭据。也可以使用已有的 `ocr.credential_ref` 或 `ocr.options.credential`，请勿把密钥写入仓库。纯 OCR 请求没有翻译凭据，需要明确提供 OCR 凭据或设置服务端环境变量。

```json
{
  "ocr": {
    "provider": "deepseek_ocr",
    "page_ranges": "1-3"
  }
}
```

## 识别与限制

- 只接受上传的 PDF，不支持外部文件 URL。单次最多 1000 页、100 MiB。指定页码时，先在本地提取选定页。
- 使用 `rich_layout_recognition` 整份提交，识别完成后再进入翻译。仅对 HTTP 429、503 自动重试，最多重试两次。
- 将版面标记转换为 `generic_flat_ocr`，按原始页面尺寸换算为 PDF 坐标，生成 `ocr/normalized/document.v1.json`。图片、表格和独立公式作为非正文区域保留，不翻译其内部文字。
- 缺页、内容截断或坐标无效时任务失败。不要直接重试含有不完整结果的整本书，建议先选少量页面确认效果。
