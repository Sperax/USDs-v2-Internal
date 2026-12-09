// SPDX-License-Identifier: MIT
pragma solidity 0.8.19;

import {Ownable} from "@openzeppelin/contracts/access/Ownable.sol";

interface IDiaOracle {
    function getValue(string memory key) external view returns (uint128 price, uint128 lastUpdateTime);
}

/// @title Oracle contract for USDs protocol for SPA token
/// @author Sperax Foundation
/// @notice Provides the SPA price from the DIA oracle (aggregated across multiple CEXs and DEXs).
/// @dev Uniswap V3 TWAP leg removed: on-chain SPA pools are too thin to resist price manipulation.
contract SPAOracle is Ownable {
    address public constant SPA = 0x5575552988A3A80504bBaeB1311674fCFd40aD4B;
    // DIA Lumina oracle on Arbitrum; returns SPA/USD with 18 decimals.
    address public constant DIA_ORACLE = 0xDe3112E62c1aA59f91725A344D560753dFF053ba;
    string public constant DIA_KEY = "SPA/USD";
    uint256 private constant DIA_PRECISION = 1e18;
    uint256 private constant SPA_PRICE_PRECISION = 1e8;
    // DIA heartbeat is 24h; 1h buffer for update delivery latency.
    uint256 private constant DEFAULT_DIA_MAX_TIME_THRESHOLD = 25 hours;
    // Lower bound for the max time threshold.
    uint256 private constant MIN_DIA_MAX_TIME_THRESHOLD = 120;

    uint256 public diaMaxTimeThreshold;

    // Events
    event DIAMaxTimeThresholdUpdated(uint256 diaMaxTimeThreshold);

    // Custom error messages
    error PriceTooOld();
    error InvalidPrice();
    error InvalidTime();

    /// @notice Constructor of SPAOracle contract.
    /// @dev Sets `diaMaxTimeThreshold` to `DEFAULT_DIA_MAX_TIME_THRESHOLD`.
    constructor() {
        updateDIAMaxTimeThreshold(DEFAULT_DIA_MAX_TIME_THRESHOLD);
    }

    /// @notice Get SPA price.
    /// @dev Reverts if the DIA price is zero or older than `diaMaxTimeThreshold`.
    /// @return uint256 SPA price, scaled by SPA_PRICE_PRECISION.
    /// @return uint256 SPA_PRICE_PRECISION.
    function getPrice() external view returns (uint256, uint256) {
        (uint128 spaDiaPrice, uint128 lastUpdated) = IDiaOracle(DIA_ORACLE).getValue(DIA_KEY);

        if (block.timestamp - lastUpdated > diaMaxTimeThreshold) {
            revert PriceTooOld();
        }

        // scale DIA price from DIA_PRECISION to SPA_PRICE_PRECISION
        uint256 spaPrice = (uint256(spaDiaPrice) * SPA_PRICE_PRECISION) / DIA_PRECISION;
        if (spaPrice == 0) {
            revert InvalidPrice();
        }

        return (spaPrice, SPA_PRICE_PRECISION);
    }

    /// @notice Update the max allowed age of the DIA price.
    /// @param _maxTime max age of price feed from DIA.
    function updateDIAMaxTimeThreshold(uint256 _maxTime) public onlyOwner {
        if (_maxTime <= MIN_DIA_MAX_TIME_THRESHOLD) {
            revert InvalidTime();
        }

        diaMaxTimeThreshold = _maxTime;
        emit DIAMaxTimeThresholdUpdated(_maxTime);
    }
}
