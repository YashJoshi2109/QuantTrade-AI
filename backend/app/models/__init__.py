from app.models.user import User
from app.models.community import (
    Community,
    CommunityMember,
    Post,
    Comment,
    Vote,
    Reaction,
    Notification,
    UserFollow,
    ModerationReport,
    ModerationAction,
    AuditLog,
    Bookmark,
    CommunityBan,
)
from app.models.symbol import Symbol
from app.models.price import PriceBar
from app.models.watchlist import Watchlist
from app.models.news import NewsArticle
from app.models.filing import Filing, FilingChunk
from app.models.chat_history import ChatHistory
from app.models.billing import BillingCustomer, Subscription, BillingEvent, ConnectedAccount

# Enhanced models
from app.models.fundamentals import Fundamentals
from app.models.portfolio import (
    Portfolio,
    Position,
    Transaction,
    TransactionType,
    PortfolioSnapshot,
)
from app.models.realtime_quote import RealtimeQuote, MarketIndex, QuoteHistory
from app.models.ml_model import MLModel
from app.models.ml_monitoring import MLFeatureStat, MLPredictionStat
from app.models.ml_training import TrainingRun, TrainingShard, TrainingArtifact, ModelVersion
from app.models.ml_experiment import MLExperiment, MLShadowScore, MLShadowIC
from app.models.ml_governance import MLModelVersionRecord, MLGovernanceAuditLog, MLProductionPointer
from app.models.messaging import DMConversation, ConversationParticipant, Message, UserBlock
from app.models.sec_usage import SecAPIUsage

# MVP Lean models (PostgreSQL-backed caches)
from app.models.quote_snapshot import QuoteSnapshot
from app.models.news_cache import NewsCache
from app.models.symbols_master import SymbolsMaster

# Auth extension
from app.models.passkey_credential import PasskeyCredential

# Exchange universe (ranked stock batch ingestion)
from app.models.exchange_ranked_symbol import ExchangeRankedSymbol

# Model Index Engine
from app.models.model_index import ModelIndexSnapshot, BasketHolding, FactorScoreHistory

# SEC EDGAR financial data
from app.models.edgar import CompanyEDGAR, FinancialStatement, StatementRefreshState

# Paid-AI usage accounting + deterministic result cache (app.services.ai_guard)
from app.models.ai_usage import AIUsageEvent, AIResultCache

# Copilot router decisions (app.services.copilot.route_log)
from app.models.copilot_route_event import CopilotRouteEvent

__all__ = [
    "AIUsageEvent",
    "AIResultCache",
    "CopilotRouteEvent",
    "User",
    "Symbol",
    "PriceBar",
    "Watchlist",
    "NewsArticle",
    "Filing",
    "FilingChunk",
    "ChatHistory",
    "BillingCustomer",
    "Subscription",
    "BillingEvent",
    "ConnectedAccount",
    "Fundamentals",
    "Portfolio",
    "Position",
    "Transaction",
    "TransactionType",
    "PortfolioSnapshot",
    "RealtimeQuote",
    "MarketIndex",
    "QuoteHistory",
    "MLModel",
    "MLFeatureStat",
    "MLPredictionStat",
    # MVP Lean
    "QuoteSnapshot",
    "NewsCache",
    "SymbolsMaster",
    "SecAPIUsage",
    "PasskeyCredential",
    "ExchangeRankedSymbol",
    "ModelIndexSnapshot",
    "BasketHolding",
    "FactorScoreHistory",
    "UserFollow",
    "ModerationReport",
    "ModerationAction",
    "AuditLog",
    "Bookmark",
    "CommunityBan",
    # ML Training Pipeline
    "TrainingRun",
    "TrainingShard",
    "TrainingArtifact",
    "ModelVersion",
    # SEC EDGAR
    "CompanyEDGAR",
    "FinancialStatement",
]

# Async report job results (app.services.reports, DungBeetle pattern)
from app.models.report_job import ReportResult

# Free / public-domain datasets (SEC FSDS, Form 4, 13F, FINRA, Treasury/FRED/BLS/Fama-French, filing text metrics)
from app.models.public_data import (  # noqa: E402,F401
    PublicDataLoad, PitFundamentalFact, InsiderTransaction, InstitutionalHolding,
    InstitutionalOwnershipSummary, ShortInterest, ShortSaleVolume, MacroObservation, FilingLanguageMetric,
)

# AI stock briefs (nightly Message Batches job, app.services.stock_briefs)
from app.models.stock_brief import StockBrief, StockBriefRun

# Nightly end-of-day verification of bars and portfolio P&L (app.services.eod_verify)
from app.models.eod_verification import EodVerificationRun, EodVerificationIssue  # noqa: E402,F401
