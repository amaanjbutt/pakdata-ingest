"""Central job registry.

Kept separate from `ingestion.run` (the CLI) so both the CLI runner and the
scheduler service import the same `JOBS` map without a circular dependency.
Add every new job here once it subclasses `IngestionJob`.
"""
from __future__ import annotations

from ingestion.framework import IngestionJob
from ingestion.jobs.amis_prices import AmisPricesAllJob, AmisPricesJob
from ingestion.jobs.cost_of_living import CostOfLivingJob
from ingestion.jobs.data_quality import DataQualityJob
from ingestion.jobs.derive_auctions import DeriveAuctionsJob
from ingestion.jobs.derive_indicators import DeriveIndicatorsJob
from ingestion.jobs.derive_kibor import DeriveKiborJob
from ingestion.jobs.easydata_sync import EasyDataSyncJob
from ingestion.jobs.fbr_additional_duty import FbrAdditionalCustomsDutyJob
from ingestion.jobs.fbr_customs_concessions import FbrCustomsConcessionsJob
from ingestion.jobs.fbr_customs_tariff import FbrCustomsTariffJob
from ingestion.jobs.fbr_regulatory_duty import FbrRegulatoryDutyJob
from ingestion.jobs.fbr_sales_tax_schedules import FbrSalesTaxSchedulesJob
from ingestion.jobs.fbr_valuation_rulings import FbrValuationRulingsJob
from ingestion.jobs.ffd_river_flows import FfdRiverFlowsJob
from ingestion.jobs.mufap_fund_navs import MufapFundNavsJob
from ingestion.jobs.mufap_fund_returns import MufapFundReturnsJob
from ingestion.jobs.mufap_debt_prices import MufapDebtPricesJob
from ingestion.jobs.mufap_fund_stats import MufapFundStatsJob
from ingestion.jobs.mufap_fund_portfolio import MufapFundPortfolioJob
from ingestion.jobs.mufap_debt_trades import MufapDebtTradesJob
from ingestion.jobs.mufap_tfc_valuations import MufapTfcValuationsJob
from ingestion.jobs.mufap_pkrv import MufapPkrvJob
from ingestion.jobs.nepra_disco_performance import NepraDiscoPerformanceJob
from ingestion.jobs.nepra_fca import NepraFcaJob
from ingestion.jobs.nepra_generation import NepraGenerationJob
from ingestion.jobs.nepra_soi import NepraSoiJob
from ingestion.jobs.nepra_tariffs import NepraTariffsJob
from ingestion.jobs.pbs_agri_census import PbsAgriCensusJob
from ingestion.jobs.pbs_census_2023 import PbsCensus2023Job
from ingestion.jobs.pbs_cpi_groups import PbsCpiGroupsJob
from ingestion.jobs.pbs_cpi_monthly import PbsCpiMonthlyJob
from ingestion.jobs.pbs_economic_census import PbsEconomicCensusJob
from ingestion.jobs.pbs_external_trade import PbsExternalTradeJob
from ingestion.jobs.pbs_hies import PbsHiesJob
from ingestion.jobs.ismo_merit_order import IsmoMeritOrderJob
from ingestion.jobs.ismo_power import IsmoPowerJob
from ingestion.jobs.pbs_census_history import PbsCensusHistoryJob
from ingestion.jobs.pbs_pslm import PbsPslmJob
from ingestion.jobs.pbs_trade_hs import PbsTradeHsJob
from ingestion.jobs.pbs_lfs import PbsLfsJob
from ingestion.jobs.pbs_lsm import PbsLsmJob
from ingestion.jobs.pbs_spi_weekly import PbsSpiWeeklyJob
from ingestion.jobs.pcga_cotton_arrivals import PcgaCottonArrivalsJob
from ingestion.jobs.pso_fuel_prices import PsoFuelPricesJob
from ingestion.jobs.kpt_shipping import KptShippingJob
from ingestion.jobs.kpt_tonnage_history import KptTonnageHistoryJob
from ingestion.jobs.kpt_vessel_history import KptVesselHistoryJob
from ingestion.jobs.pqa_port_performance import PqaPortPerformanceJob
from ingestion.jobs.pqa_shipping import PqaShippingJob
from ingestion.jobs.pta_telecom import PtaTelecomJob
from ingestion.jobs.sbp_auctions import SbpAuctionsJob
from ingestion.jobs.sbp_kibor import SbpKiborJob
from ingestion.jobs.sbp_msb_vintages import SbpMsbFetchJob, VintagesRefreshJob
from ingestion.jobs.sbp_payment_systems import SbpPaymentSystemsJob
from ingestion.jobs.sbp_policy_rate import SbpPolicyRateJob
from ingestion.jobs.sbp_sme_finance import SbpSmeFinanceJob
from ingestion.jobs.sindh_amis_prices import SindhAmisPricesJob
from ingestion.jobs.wapda_river_flows import WapdaRiverFlowsJob

JOBS: dict[str, type[IngestionJob]] = {
    SbpKiborJob.name: SbpKiborJob,
    PbsSpiWeeklyJob.name: PbsSpiWeeklyJob,
    CostOfLivingJob.name: CostOfLivingJob,
    DeriveAuctionsJob.name: DeriveAuctionsJob,
    DeriveKiborJob.name: DeriveKiborJob,
    DeriveIndicatorsJob.name: DeriveIndicatorsJob,
    AmisPricesJob.name: AmisPricesJob,
    AmisPricesAllJob.name: AmisPricesAllJob,
    DataQualityJob.name: DataQualityJob,
    EasyDataSyncJob.name: EasyDataSyncJob,
    SbpPolicyRateJob.name: SbpPolicyRateJob,
    MufapPkrvJob.name: MufapPkrvJob,
    SbpAuctionsJob.name: SbpAuctionsJob,
    MufapFundNavsJob.name: MufapFundNavsJob,
    MufapFundReturnsJob.name: MufapFundReturnsJob,
    MufapFundStatsJob.name: MufapFundStatsJob,
    MufapFundPortfolioJob.name: MufapFundPortfolioJob,
    MufapDebtTradesJob.name: MufapDebtTradesJob,
    MufapDebtPricesJob.name: MufapDebtPricesJob,
    MufapTfcValuationsJob.name: MufapTfcValuationsJob,
    PbsExternalTradeJob.name: PbsExternalTradeJob,
    PbsCpiMonthlyJob.name: PbsCpiMonthlyJob,
    PbsLsmJob.name: PbsLsmJob,
    PbsCpiGroupsJob.name: PbsCpiGroupsJob,
    PtaTelecomJob.name: PtaTelecomJob,
    FfdRiverFlowsJob.name: FfdRiverFlowsJob,
    PqaShippingJob.name: PqaShippingJob,
    PqaPortPerformanceJob.name: PqaPortPerformanceJob,
    KptShippingJob.name: KptShippingJob,
    KptVesselHistoryJob.name: KptVesselHistoryJob,  # GHA ports.yml (kpt.gov.pk)
    KptTonnageHistoryJob.name: KptTonnageHistoryJob,  # one-off, from the PC (kpt.gov.pk)
    SbpPaymentSystemsJob.name: SbpPaymentSystemsJob,
    SbpSmeFinanceJob.name: SbpSmeFinanceJob,
    SbpMsbFetchJob.name: SbpMsbFetchJob,
    VintagesRefreshJob.name: VintagesRefreshJob,
    PsoFuelPricesJob.name: PsoFuelPricesJob,
    SindhAmisPricesJob.name: SindhAmisPricesJob,
    PcgaCottonArrivalsJob.name: PcgaCottonArrivalsJob,
    # Run from a workstation (the publishers block the VPS); annual / one-off sources.
    NepraGenerationJob.name: NepraGenerationJob,
    NepraDiscoPerformanceJob.name: NepraDiscoPerformanceJob,
    NepraFcaJob.name: NepraFcaJob,
    NepraSoiJob.name: NepraSoiJob,
    NepraTariffsJob.name: NepraTariffsJob,
    PbsCensus2023Job.name: PbsCensus2023Job,
    PbsEconomicCensusJob.name: PbsEconomicCensusJob,
    PbsAgriCensusJob.name: PbsAgriCensusJob,
    PbsLfsJob.name: PbsLfsJob,
    PbsHiesJob.name: PbsHiesJob,
    IsmoPowerJob.name: IsmoPowerJob,
    IsmoMeritOrderJob.name: IsmoMeritOrderJob,
    PbsTradeHsJob.name: PbsTradeHsJob,
    PbsCensusHistoryJob.name: PbsCensusHistoryJob,
    PbsPslmJob.name: PbsPslmJob,
    WapdaRiverFlowsJob.name: WapdaRiverFlowsJob,
    # FBR answers GitHub's runners, not the VPS (customs.yml).
    FbrCustomsTariffJob.name: FbrCustomsTariffJob,
    FbrCustomsConcessionsJob.name: FbrCustomsConcessionsJob,
    FbrRegulatoryDutyJob.name: FbrRegulatoryDutyJob,
    FbrAdditionalCustomsDutyJob.name: FbrAdditionalCustomsDutyJob,
    FbrSalesTaxSchedulesJob.name: FbrSalesTaxSchedulesJob,
    FbrValuationRulingsJob.name: FbrValuationRulingsJob,
}
