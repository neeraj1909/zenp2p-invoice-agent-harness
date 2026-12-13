"""Run the mock ERP: python -m mock_erp  (port from ERP_PORT, default 8100)."""
import os

import uvicorn

if __name__ == "__main__":
    uvicorn.run("mock_erp.server:app", host="127.0.0.1", port=int(os.environ.get("ERP_PORT", "8100")),
                workers=1, log_level="warning")
