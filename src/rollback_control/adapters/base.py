"""
Base adapter interface and capability manifest contract.
"""

from abc import ABC, abstractmethod
from typing import Dict, Any, Optional

class BaseAdapter(ABC):
    def __init__(self, participant_id: str, manifest: Dict[str, Any]):
        self.participant_id = participant_id
        self.manifest = manifest

    @property
    def capabilities(self) -> Dict[str, Any]:
        return self.manifest.get("capabilities", {})

    @abstractmethod
    def execute(self, operation: str, params: Dict[str, Any], sim_time: int) -> Dict[str, Any]:
        pass

    @abstractmethod
    def query_status(self, query_key: str, sim_time: int) -> Dict[str, Any]:
        pass
