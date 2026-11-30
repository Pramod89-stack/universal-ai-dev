from abc import ABC, abstractmethod
from dataclasses import dataclass

@dataclass
class AIResult:
 text: str
 provider: str

class AIProvider(ABC):
 """Provider contract; implementations must keep credentials on the backend."""
 name = 'base'
 @abstractmethod
 def plan(self, prompt: str, context: str = '') -> AIResult: ...

class UnconfiguredProvider(AIProvider):
 name = 'unconfigured'
 def plan(self, prompt: str, context: str = '') -> AIResult:
  raise RuntimeError('No AI provider is configured. Configure a backend provider to enable planning.')

provider: AIProvider = UnconfiguredProvider()
