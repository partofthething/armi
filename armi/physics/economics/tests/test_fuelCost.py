"""Tests for the fuel cost of a core, its interface and its report."""

import dataclasses
import os
import unittest
from types import SimpleNamespace
from unittest import mock

from armi.physics.economics import economicsInterface, enrichment, fuelCost, report, settings as econSettings, summary
from armi.testing import loadTestReactor
from armi.utils import directoryChangers


class TestFuelCost(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.o, cls.r = loadTestReactor(
            customSettings={econSettings.CONF_ECON_FUEL_COST: True, "nCycles": 4, "cycleLength": 400.0}
        )
        cls.cs = cls.o.cs

    def test_inventory(self):
        """Every kg of heavy metal in the core lands in a group, scaled to the full core."""
        groups = fuelCost.fuelInventory(self.r.core)
        self.assertEqual({g.form for g in groups}, {"U-metal"})
        totalHM = sum(b.getHMMass() for b in self.r.core.iterBlocks()) * self.r.core.powerMultiplier / 1000.0
        self.assertAlmostEqual(sum(g.heavyMetal for g in groups), totalHM, places=6)
        self.assertEqual(len({round(g.assay, 5) for g in groups}), len(groups))

    def test_formOverride(self):
        groups = fuelCost.fuelInventory(self.r.core, "TRISO")
        self.assertEqual({g.form for g in groups}, {"TRISO"})

    def test_groupCost(self):
        unitCosts = fuelCost.UnitCosts.fromSettings(self.cs)
        group = fuelCost.FuelGroup("UO2", heavyMetal=1000.0, uranium=1000.0, u235=45.0)
        cost = fuelCost.costFuel([group], unitCosts).groups[0]
        req = enrichment.enrich(1000.0, 0.045)
        self.assertAlmostEqual(cost.costs["enrichment"], req.swu * self.cs[econSettings.CONF_ECON_SWU_COST])
        self.assertAlmostEqual(cost.costs["fabrication"], 1000.0 * self.cs[econSettings.CONF_ECON_FAB_COST_UO2])
        self.assertAlmostEqual(cost.oreUranium, req.feed / (1 - self.cs[econSettings.CONF_ECON_CONVERSION_LOSS]))

    def test_optimizedTails(self):
        cs = self.cs.modified(newSettings={econSettings.CONF_ECON_OPTIMIZE_TAILS: True})
        unitCosts = fuelCost.UnitCosts.fromSettings(cs)
        self.assertNotAlmostEqual(unitCosts.tailsAssay, self.cs[econSettings.CONF_ECON_TAILS_ASSAY])

    def test_levelizedCost(self):
        lc = economicsInterface.costCore(self.r.core, self.cs)
        self.assertEqual(len(lc.charges), 4)
        self.assertEqual(lc.source, "projected")
        initialCore = lc.fuelCost
        self.assertAlmostEqual(lc.costs[0].total, initialCore.total)

        spend = lc.spendByCategory()
        backEnd = lc.totalGeneration * self.cs[econSettings.CONF_ECON_BACK_END_COST]
        self.assertAlmostEqual(spend["backEnd"], backEnd)
        self.assertAlmostEqual(lc.totalSpend, 4 * initialCore.total + backEnd)
        self.assertAlmostEqual(lc.undiscountedLcoe, lc.totalSpend / lc.totalGeneration)
        self.assertGreater(lc.lcoe, lc.undiscountedLcoe)
        self.assertAlmostEqual(sum(lc.lcoeByCategory().values()), lc.lcoe)
        self.assertIn("Fuel cycle cost", economicsInterface.summarize(lc))
        self.assertIn("/SWU", lc.unitCosts.describe())

        # ore is paid its lead time before the initial core is loaded
        oreYear = lc.cashFlows("ore")[0][0]
        self.assertAlmostEqual(oreYear, -self.cs[econSettings.CONF_ECON_LEAD_ORE])

    def test_initialFuelCostUsesCachedCharges(self):
        """Reading the initial core reuses the cached cost of every charge."""
        lc = economicsInterface.costCore(self.r.core, self.cs)
        with mock.patch.object(fuelCost, "costFuel", wraps=fuelCost.costFuel) as costFuel:
            first = lc.fuelCost
            second = lc.fuelCost
        self.assertIs(first, second)
        self.assertEqual(costFuel.call_count, len(lc.charges))

    def test_leadTimesCostMoney(self):
        """Paying for fuel earlier raises its levelized cost, and does not change what is paid."""
        lc = economicsInterface.costCore(self.r.core, self.cs)
        noLead = lc.repriced(dataclasses.replace(lc.unitCosts, leadTimes={}))
        self.assertGreater(lc.lcoe, noLead.lcoe)
        self.assertAlmostEqual(lc.totalSpend, noLead.totalSpend)

    def test_quantities(self):
        core = economicsInterface.costCore(self.r.core, self.cs).fuelCost
        self.assertAlmostEqual(core.oreUranium * (1 - core.unitCosts.conversionLoss), core.feed)
        self.assertAlmostEqual(core.feed - core.uranium, core.tails)
        self.assertGreater(core.u3o8Lb, core.oreUranium * 2.2)

    def test_cycleSummaries(self):
        lc = economicsInterface.costCore(self.r.core, self.cs)
        summaries = lc.cycleSummaries()
        self.assertEqual(len(summaries), 4)
        self.assertAlmostEqual(sum(s.total for s in summaries), lc.totalSpend)
        self.assertAlmostEqual(sum(s.generation for s in summaries), lc.totalGeneration)

    def test_batchReloads(self):
        """A third-core reload costs a third of the initial core each later cycle."""
        cs = self.cs.modified(newSettings={econSettings.CONF_ECON_RELOAD_FRACTION: 1 / 3})
        lc = economicsInterface.costCore(self.r.core, cs)
        self.assertAlmostEqual(lc.costs[1].total, lc.fuelCost.total / 3)
        self.assertGreater(lc.cycleSummaries()[0].costPerMWh, lc.cycleSummaries()[1].costPerMWh)

    def test_sensitivities(self):
        lc = economicsInterface.costCore(self.r.core, self.cs)
        rows = {name: (low, high) for name, low, high, _, _ in lc.sensitivities()}
        low, high = rows[fuelCost.CATEGORY_LABELS["ore"]]
        self.assertLess(low, lc.lcoe)
        self.assertGreater(high, lc.lcoe)
        cfLow, cfHigh = rows["Capacity factor"]
        self.assertGreater(cfLow, cfHigh)

    def test_reloadsFromRun(self):
        """Fresh assemblies the fuel management loads at a cycle's start become that cycle's reload."""
        cs = self.cs.modified(newSettings={econSettings.CONF_ECON_RELOADS: "run"})
        interface = economicsInterface.EconomicsInterface(self.r, cs)
        interface.interactInit()
        self.assertEqual(interface.levelizedCost.source, "projected")

        old = next(a for a in self.r.core if fuelCost.isFresh(a))
        for b in old:
            b.p.percentBu = 1.0
        fresh = self.r.core.createAssemblyOfType(old.getType(), cs=cs)
        self.r.core.removeAssembly(old, discharge=True)
        self.r.core.add(fresh, old.spatialLocator)
        try:
            interface.interactBOC(1)
            interface.interactBOC(2)
            interface.interactEOL()
        finally:
            self.r.core.removeAssembly(fresh, discharge=False)
            self.r.core.add(old, fresh.spatialLocator)
            for b in old:
                b.p.percentBu = 0.0

        lc = interface.levelizedCost
        self.assertEqual(lc.source, "run")
        self.assertEqual([ch.cycle for ch in lc.reloads], [1])
        expected = sum(b.getHMMass() for b in fresh) * self.r.core.powerMultiplier / 1000.0
        self.assertAlmostEqual(lc.costs[1].heavyMetal, expected, places=6)
        self.assertIsNone(lc.cycleSummaries()[2].loaded)

    def test_reloadSourceAuto(self):
        self.assertFalse(economicsInterface.reloadsFromRun(self.cs.modified(newSettings={"fuelHandlerName": ""})))
        withHandler = self.cs.modified(newSettings={"fuelHandlerName": "SomeFuelHandler"})
        self.assertTrue(economicsInterface.reloadsFromRun(withHandler))

    def test_interfaceAndReport(self):
        interface = self.o.getInterface("economics")
        self.assertIsNotNone(interface)
        with directoryChangers.TemporaryDirectoryChanger():
            interface.cs = self.cs.modified(
                newSettings={econSettings.CONF_ECON_FUEL_COST_REPORT: True, econSettings.CONF_ECON_RELOADS: "projected"}
            )
            interface.interactInit()
            self.assertGreater(self.r.core.p.fuelCostInitialCore, 0.0)
            self.assertGreater(self.r.core.p.fuelCostLcoe, 0.0)
            self.assertTrue(os.path.exists(f"{self.cs.caseTitle}-fuel-cost.pdf"))

    def test_dischargeBurnup(self):
        """Whole-core reloads burn each load for one cycle: thermal energy of a cycle over the core's heavy metal."""
        lc = economicsInterface.costCore(self.r.core, self.cs)
        cycle = lc.cycles[0]
        perCycle = lc.thermalPowerMW * cycle.capacityFactor * cycle.length * 365.25
        self.assertAlmostEqual(lc.dischargeBurnup, perCycle / lc.fuelCost.heavyMetal)

    def test_cycleLength(self):
        """The cycle length is reported in calendar months and days and in full-power days."""
        lc = economicsInterface.costCore(self.r.core, self.cs)
        months, days, fullPowerDays = summary.cycleLength(lc)
        self.assertAlmostEqual(days, 400.0)
        self.assertAlmostEqual(months, 400.0 / 365.25 * 12)
        self.assertAlmostEqual(fullPowerDays, 400.0 * lc.cycles[0].capacityFactor)
        text = summary.cycleLengthText(lc)
        self.assertIn(f"{months:.1f} months", text)
        self.assertIn("x 4 cycles", text)
        self.assertIn(f"{months:.1f} months", summary.basisLine(lc))
        self.assertEqual(summary.utilization(lc)[0][0], "Cycle length")
        self.assertIn("Cycle length: ", economicsInterface.summarize(lc))

    def test_reportPath(self):
        with directoryChangers.TemporaryDirectoryChanger():
            levelized = economicsInterface.costCore(self.r.core, self.cs)
            self.assertEqual(report.writeFuelCostReport(levelized, "cost.pdf"), "cost.pdf")
            cs = self._withItems(
                rods={"price": 100.0, "per": "pin", "component": "fuel"},
                control={"price": 1e5, "per": "each", "count": 10, "lifeYears": 2.0},
            )
            withItems = economicsInterface.costCore(self.r.core, cs)
            self.assertEqual(report.writeFuelCostReport(withItems, "items.pdf"), "items.pdf")

    def _withItems(self, **items):
        return self.cs.modified(newSettings={econSettings.CONF_ECON_COST_ITEMS: items})

    def test_itemInventory(self):
        """A pin item counts each fuel assembly's pins once, however many axial blocks the rods run through."""
        item = fuelCost.CostItem("fuel rods", 10.0, "pin", "fuel")
        pins = assemblies = 0.0
        for a in self.r.core:
            perBlock = [c.getDimension("mult") / b.getSymmetryFactor() for b in a for c in b if c.name == "fuel"]
            if perBlock:
                pins += max(perBlock)
                assemblies += 1.0 / max(b.getSymmetryFactor() for b in a if b.getComponentByName("fuel"))
        quantities = fuelCost.itemInventory(self.r.core, [item, fuelCost.CostItem("a", 1.0, "assembly", "fuel")])
        self.assertGreater(pins, 0.0)
        self.assertAlmostEqual(quantities["fuel rods"], pins * self.r.core.powerMultiplier)
        self.assertAlmostEqual(quantities["a"], assemblies * self.r.core.powerMultiplier)
        kg = fuelCost.itemInventory(self.r.core, [fuelCost.CostItem("kg", 1.0, "kg", "fuel")])["kg"]
        fuelMass = sum(c.getMass() for b in self.r.core.iterBlocks() for c in b if c.name == "fuel")
        self.assertAlmostEqual(kg, fuelMass * self.r.core.powerMultiplier / 1000.0)

    def test_itemInventorySkipsCoreWithoutCountedItems(self):
        """Plant-wide items need no assembly traversal."""

        class Core:
            def __iter__(self):
                raise AssertionError("the core should not be traversed")

        item = fuelCost.CostItem("control", 1.0, "each")
        self.assertEqual(fuelCost.itemInventory(Core(), [item]), {})

    def test_pinItemsInEveryCharge(self):
        """Hardware counted in the fuel is bought again with every reload."""
        cs = self._withItems(rods={"price": 100.0, "per": "pin", "component": "fuel"})
        lc = economicsInterface.costCore(self.r.core, cs)
        pins = lc.charges[0].items["rods"]
        self.assertAlmostEqual(lc.spendByCategory()["hardware"], 4 * 100.0 * pins)
        self.assertEqual(lc.categories, fuelCost.COST_CATEGORIES)
        self.assertAlmostEqual(lc.lcoeByItem()["rods"], lc.lcoeByCategory()["hardware"])
        plain = economicsInterface.costCore(self.r.core, self.cs)
        self.assertNotIn("hardware", plain.categories)
        self.assertAlmostEqual(lc.lcoe - plain.lcoe, lc.lcoeByCategory()["hardware"])
        self.assertIn("rods $", economicsInterface.summarize(lc))

    def test_plantItemsReplacedWithCredit(self):
        """Items bought for the plant are replaced every life, and the unused life of the last is credited back."""
        cs = self._withItems(control={"price": 1e5, "per": "each", "count": 10, "lifeYears": 2.0})
        lc = economicsInterface.costCore(self.r.core, cs)
        years = 4 * 400.0 / 365.25
        flows = lc.itemCashFlows(lc.unitCosts.items[0])
        self.assertEqual(len(flows), 4)  # bought at 0, 2 and 4 years, credited at the end
        self.assertAlmostEqual(sum(f for _, f in flows), 3e6 - 1e6 * (6.0 - years) / 2.0)
        self.assertAlmostEqual(flows[-1][0], years)

        once = self._withItems(control={"price": 1e5, "per": "each", "count": 10})
        self.assertAlmostEqual(economicsInterface.costCore(self.r.core, once).spendByCategory()["hardware"], 1e6)

    def test_plantItemAtExactEndDoesNotBuyAgain(self):
        """Rounding at a whole number of replacement lives does not buy an extra item at end-of-life."""
        item = fuelCost.CostItem("control", 100.0, "each", count=1, lifeYears=0.1)
        lc = SimpleNamespace(
            years=0.30000000000000004,
            unitCosts=SimpleNamespace(leadTime=lambda category: 0.25),
        )
        flows = fuelCost.FuelCycleCost.itemCashFlows(lc, item)
        self.assertEqual([round(t, 12) for t, amount in flows if amount > 0], [-0.25, -0.15, -0.05])
        self.assertAlmostEqual(flows[-1][1], 0.0)

    def test_badItems(self):
        with self.assertRaises(ValueError):
            fuelCost.CostItem("x", 1.0, "rod", "fuel")
        with self.assertRaises(ValueError):
            fuelCost.CostItem("x", 1.0, "pin")
        for kwargs in (
            {"price": None},
            {"price": float("nan")},
            {"price": 1.0, "count": -1},
            {"price": 1.0, "lifeYears": -1},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                fuelCost.CostItem("x", per="each", **kwargs)

    def test_fullPowerDays(self):
        """Levelizing over a shorter cycle buys the same fuel for less electricity."""
        lc = economicsInterface.costCore(self.r.core, self.cs)
        cf = lc.cycles[0].capacityFactor
        short = lc.withFullPowerDays(200.0 * cf)
        self.assertAlmostEqual(short.totalGeneration, lc.totalGeneration / 2)
        self.assertAlmostEqual(short.years, lc.years / 2)
        self.assertAlmostEqual(short.charges[1].time, short.cycles[1].start)
        self.assertAlmostEqual(short.naturalUraniumPerGWh, 2 * lc.naturalUraniumPerGWh)
        self.assertGreater(short.lcoe, lc.lcoe)
        self.assertAlmostEqual(lc.withFullPowerDays([400.0 * cf] * 4).lcoe, lc.lcoe)
        with self.assertRaises(ValueError):
            lc.withFullPowerDays([100.0, 200.0])

    def test_invalidCycleTiming(self):
        lc = economicsInterface.costCore(self.r.core, self.cs)
        for bad in (0.0, -1.0, float("nan"), float("inf")):
            with self.subTest(days=bad), self.assertRaises(ValueError):
                lc.withFullPowerDays(bad)
        for bad in (0.0, -0.5, float("nan"), float("inf")):
            with self.subTest(capacityFactor=bad), self.assertRaises(ValueError):
                lc.withCapacityFactor(bad)

    def test_decayOnlyCyclesSurviveRetiming(self):
        lc = economicsInterface.costCore(self.r.core, self.cs)
        cycles = [
            dataclasses.replace(cycle, capacityFactor=0.0 if i == 0 else cycle.capacityFactor)
            for i, cycle in enumerate(lc.cycles)
        ]
        lc = dataclasses.replace(lc, cycles=cycles)

        changed = lc.withCapacityFactor(0.5)
        self.assertEqual(changed.cycles[0].capacityFactor, 0.0)
        self.assertEqual(changed.cycles[0].length, lc.cycles[0].length)
        self.assertEqual(changed.cycles[1].capacityFactor, 0.5)

        retimed = lc.withFullPowerDays([0.0] + [100.0] * (len(lc.cycles) - 1))
        self.assertEqual(retimed.cycles[0].capacityFactor, 0.0)
        self.assertEqual(retimed.cycles[0].length, lc.cycles[0].length)
        with self.assertRaises(ValueError):
            lc.withFullPowerDays([100.0] * len(lc.cycles))

        decayOnly = dataclasses.replace(
            lc, cycles=[dataclasses.replace(cycle, capacityFactor=0.0) for cycle in lc.cycles]
        )
        unchanged = decayOnly.withFullPowerDays(0.0)
        self.assertEqual([cycle.length for cycle in unchanged.cycles], [cycle.length for cycle in decayOnly.cycles])

    def test_setFullPowerDays(self):
        interface = economicsInterface.EconomicsInterface(self.r, self.cs)
        interface.interactInit()
        before = self.r.core.p.fuelCycleNaturalUranium
        self.assertGreater(before, 0.0)
        interface.setFullPowerDays(200.0 * interface.levelizedCost.cycles[0].capacityFactor)
        self.assertAlmostEqual(self.r.core.p.fuelCycleNaturalUranium, 2 * before)

    def test_offByDefault(self):
        cs = self.cs.modified(newSettings={econSettings.CONF_ECON_FUEL_COST: False})
        self.assertIsNone(economicsInterface.describeInterfaces(cs))


class TestSummary(unittest.TestCase):
    def test_cumulativeSpendIncludesFinalCashFlow(self):
        """The last sample is exactly plant end, so a payment there is not lost to rounding."""
        flows = [(-2.0, 1.0), (0.3, 2.0)]
        lc = SimpleNamespace(
            purchases=flows,
            years=0.3,
            categories=("hardware",),
            cashFlows=lambda category: flows,
        )
        times, paid = summary.cumulativeSpend(lc, points=300)
        self.assertEqual(times[-1], 0.3)
        self.assertAlmostEqual(paid["hardware"][-1], 3e-6)

    def test_cycleLengthTextAveragesDifferentFullPowerDays(self):
        cycles = [
            SimpleNamespace(length=1.0, capacityFactor=1.0),
            SimpleNamespace(length=1.0, capacityFactor=0.5),
        ]
        text = summary.cycleLengthText(SimpleNamespace(cycles=cycles))
        self.assertIn(" average", text)
        self.assertNotIn(" each", text)


class TestClassifyFuelForm(unittest.TestCase):
    @staticmethod
    def _component(masses, blockMasses=None):
        """A stand-in component whose masses (g) come from dicts keyed by element."""

        def mass(table):
            return lambda element: table.get(element, 0.0)

        block = None
        if blockMasses is not None:
            block = SimpleNamespace(getMass=mass(blockMasses), getHMMass=lambda: blockMasses.get("U", 0.0))
        return SimpleNamespace(parent=block, getMass=mass(masses), getHMMass=lambda: masses.get("U", 0.0))

    def test_forms(self):
        oxide = {"U": 88.0, "O": 12.0}
        self.assertEqual(fuelCost.classifyFuelForm(self._component(oxide)), "UO2")
        self.assertEqual(fuelCost.classifyFuelForm(self._component({"U": 90.0, "ZR": 10.0})), "U-metal")
        compact = {"U": 10.0, "O": 1.2, "C": 80.0, "SI": 5.0}
        self.assertEqual(fuelCost.classifyFuelForm(self._component(oxide, compact)), "TRISO")

    def test_absorberCarbonIsNotTriso(self):
        """An LWR assembly with steel (Si) and B4C (C) is still UO2."""
        assembly = {"U": 1000.0, "O": 134.0, "C": 0.2, "SI": 0.04}
        self.assertEqual(fuelCost.classifyFuelForm(self._component({"U": 88.0, "O": 12.0}, assembly)), "UO2")
