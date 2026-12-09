// SPDX-License-Identifier: UNLICENSED
pragma solidity 0.8.19;

import {SPAOracle, IDiaOracle} from "../../contracts/oracle/SPAOracle.sol";
import {IUniswapV3Factory} from "@uniswap/v3-core/contracts/interfaces/IUniswapV3Factory.sol";
import {BaseTest} from "../utils/BaseTest.sol";

interface IChainlinkOracle {
    struct TokenData {
        address source;
        uint96 timeout;
        uint256 precision;
    }

    function setTokenData(address _token, TokenData memory _tokenData) external;

    function getTokenPrice(address _token) external view returns (uint256, uint256);
}

interface IMasterOracle {
    function updateTokenPriceFeed(address token, address source, bytes calldata msgData) external;

    function removeTokenPriceFeed(address _token) external;
}

abstract contract BaseUniOracleTest is BaseTest {
    address public constant UNISWAP_FACTORY = 0x1F98431c8aD98523631AE4a59f267346ea31F984;
    address masterOracle;
    address chainlinkOracle;

    event UniMAPriceDataChanged(address quoteToken, uint24 feeTier, uint32 maPeriod);
    event MasterOracleUpdated(address newOracle);

    error FeedUnavailable();
    error InvalidAddress();
    error QuoteTokenFeedMissing();

    function setUp() public virtual override {
        super.setUp();
        setArbitrumFork();
        vm.startPrank(USDS_OWNER);
        masterOracle = deployCode("MasterPriceOracle.sol");

        chainlinkOracle = deployCode("ChainlinkOracle.sol", abi.encode(new IChainlinkOracle.TokenData[](0)));
        IChainlinkOracle.TokenData memory usdcData =
            IChainlinkOracle.TokenData(0x50834F3163758fcC1Df9973b6e91f0F0F0434aD3, 25 hours, 1e8);

        IChainlinkOracle(chainlinkOracle).setTokenData(USDCe, usdcData);

        IMasterOracle(masterOracle)
            .updateTokenPriceFeed(
                USDCe, address(chainlinkOracle), abi.encodeWithSelector(IChainlinkOracle.getTokenPrice.selector, USDCe)
            );

        vm.stopPrank();
    }
}

contract SPAOracleTest is BaseTest {
    address public constant DIA_ORACLE = 0xDe3112E62c1aA59f91725A344D560753dFF053ba;
    uint256 public constant SPA_PRICE_PRECISION = 1e8;
    uint256 public constant DIA_PRECISION = 1e18;
    uint256 public constant DEFAULT_MAX_TIME = 25 hours;

    SPAOracle public spaOracle;

    event DIAMaxTimeThresholdUpdated(uint256 diaMaxTimeThreshold);

    error InvalidTime();
    error InvalidPrice();
    error PriceTooOld();

    function setUp() public virtual override {
        super.setUp();
        setArbitrumFork();
        vm.prank(USDS_OWNER);
        spaOracle = new SPAOracle();
    }

    function _mockDIA(uint128 _price, uint128 _lastUpdated) internal {
        vm.mockCall(
            DIA_ORACLE,
            abi.encodeWithSelector(IDiaOracle.getValue.selector, "SPA/USD"),
            abi.encode(_price, _lastUpdated)
        );
    }
}

contract Test_Init is SPAOracleTest {
    function test_initialization() public {
        assertEq(spaOracle.owner(), USDS_OWNER);
        assertEq(spaOracle.DIA_ORACLE(), DIA_ORACLE);
        assertEq(spaOracle.DIA_KEY(), "SPA/USD");
        assertEq(spaOracle.diaMaxTimeThreshold(), DEFAULT_MAX_TIME);
    }
}

contract Test_GetPrice is SPAOracleTest {
    function test_GetPrice_liveDIAFeed() public {
        (uint128 diaPrice, uint128 lastUpdated) = IDiaOracle(DIA_ORACLE).getValue("SPA/USD");
        assertGt(diaPrice, 0);
        assertLe(block.timestamp - lastUpdated, DEFAULT_MAX_TIME);

        (uint256 price, uint256 precision) = spaOracle.getPrice();
        assertEq(precision, SPA_PRICE_PRECISION);
        assertEq(price, (uint256(diaPrice) * SPA_PRICE_PRECISION) / DIA_PRECISION);
    }

    function test_GetPrice_scalesTo1e8() public {
        // $0.002 with 18 decimals
        _mockDIA(2e15, uint128(block.timestamp));
        (uint256 price, uint256 precision) = spaOracle.getPrice();
        assertEq(price, 200_000);
        assertEq(precision, SPA_PRICE_PRECISION);
    }

    function testFuzz_GetPrice_scaling(uint128 diaPrice) public {
        vm.assume(diaPrice >= DIA_PRECISION / SPA_PRICE_PRECISION);
        _mockDIA(diaPrice, uint128(block.timestamp));
        (uint256 price,) = spaOracle.getPrice();
        assertEq(price, (uint256(diaPrice) * SPA_PRICE_PRECISION) / DIA_PRECISION);
    }

    function test_GetPrice_atMaxAge() public {
        _mockDIA(2e15, uint128(block.timestamp - DEFAULT_MAX_TIME));
        (uint256 price,) = spaOracle.getPrice();
        assertEq(price, 200_000);
    }

    function test_RevertWhen_PriceTooOld() public {
        _mockDIA(2e15, uint128(block.timestamp - DEFAULT_MAX_TIME - 1));
        vm.expectRevert(abi.encodeWithSelector(PriceTooOld.selector));
        spaOracle.getPrice();
    }

    function test_RevertWhen_PriceZero() public {
        _mockDIA(0, uint128(block.timestamp));
        vm.expectRevert(abi.encodeWithSelector(InvalidPrice.selector));
        spaOracle.getPrice();
    }

    function test_RevertWhen_PriceRoundsToZero() public {
        // below 1e-8 USD
        _mockDIA(uint128(DIA_PRECISION / SPA_PRICE_PRECISION - 1), uint128(block.timestamp));
        vm.expectRevert(abi.encodeWithSelector(InvalidPrice.selector));
        spaOracle.getPrice();
    }
}

contract Test_UpdateDIAMaxTimeThreshold is SPAOracleTest {
    function test_RevertWhen_notOwner() public {
        vm.expectRevert("Ownable: caller is not the owner");
        spaOracle.updateDIAMaxTimeThreshold(600);
    }

    function test_RevertWhen_invalidTime() public useKnownActor(USDS_OWNER) {
        vm.expectRevert(abi.encodeWithSelector(InvalidTime.selector));
        spaOracle.updateDIAMaxTimeThreshold(120);
    }

    function test_updateDIAMaxTimeThreshold() public useKnownActor(USDS_OWNER) {
        uint256 maxTime = 600;
        vm.expectEmit(true, true, true, true);
        emit DIAMaxTimeThresholdUpdated(maxTime);
        spaOracle.updateDIAMaxTimeThreshold(maxTime);
        assertEq(spaOracle.diaMaxTimeThreshold(), maxTime);
    }
}
